"""Plain-English answers, built deterministically from the result set.

Templates (not an LLM) write the headline so numbers are always exactly the
numbers in the table. That keeps answers instant and free of hallucination.
"""
from __future__ import annotations

from .semantic import SemanticModel, SemanticQuery


def fmt(value, kind: str) -> str:
    if value is None:
        return "n/a"
    if kind == "percent":
        return f"{value * 100:.1f}%"
    if kind.startswith("currency"):
        symbol = {"currency_EUR": "€", "currency_GBP": "£", "currency_INR": "₹"}.get(kind, "$")
        a = abs(value)
        sign = "-" if value < 0 else ""
        if a >= 1e9:
            return f"{sign}{symbol}{a / 1e9:.2f}B"
        if a >= 1e6:
            return f"{sign}{symbol}{a / 1e6:.2f}M"
        if a >= 1e4:
            return f"{sign}{symbol}{a / 1e3:.1f}K"
        return f"{sign}{symbol}{a:,.2f}"
    if isinstance(value, float) and not value.is_integer():
        return f"{value:,.1f}"
    return f"{int(value):,}"


def change_phrase(change) -> str:
    if change is None:
        return ""
    if abs(change) < 0.0005:
        return "flat"
    return f"{'up' if change > 0 else 'down'} {abs(change) * 100:.1f}%"


def point_or_pct(v, is_percent: bool) -> str:
    """Magnitude of a change: points for percentage metrics, percent otherwise."""
    if v is None:
        return ""
    return f"{abs(v) * 100:.1f} pts" if is_percent else f"{abs(v) * 100:.1f}%"


def metric_change(model: SemanticModel, metric: str, v) -> str:
    if v is None:
        return ""
    if abs(v) < 0.0005:
        return "flat"
    return f"{'up' if v > 0 else 'down'} {point_or_pct(v, model.is_percent(metric))}"


def describe(model: SemanticModel, q: SemanticQuery) -> list:
    """Interpretation chips: what the system understood, in business terms."""
    chips = [{"kind": "metric", "label": model.metrics[m]["label"], "value": m} for m in q.metrics]
    chips += [{"kind": "dimension", "label": f"by {model.dimensions[d]['label']}", "value": d} for d in q.dimensions]
    if q.time_grain:
        chips.append({"kind": "grain", "label": f"{q.time_grain.capitalize()}ly".replace("Dayly", "Daily"),
                      "value": q.time_grain})
    if q.time_range:
        chips.append({"kind": "time", "label": q.time_range.label or f"{q.time_range.start} to {q.time_range.end}",
                      "value": q.time_range.label})
    for f in q.filters:
        label = model.dimensions[f.dimension]["label"]
        verb = "is not" if f.op == "not_in" else "is"
        chips.append({"kind": "filter", "label": f"{label} {verb} {', '.join(map(str, f.values))}",
                      "value": f.dimension, "op": f.op})
    if q.compare:
        chips.append({"kind": "compare",
                      "label": "vs last year" if q.compare == "previous_year" else "vs previous period",
                      "value": q.compare})
    if q.limit:
        ranked = f" {model.dimensions[q.rank_dimension].get('plural', q.rank_dimension)}" if q.rank_dimension else ""
        chips.append({"kind": "limit", "label": f"{'Top' if q.order_dir == 'desc' else 'Bottom'} {q.limit}{ranked}",
                      "value": q.limit})
    return chips


def answer(model: SemanticModel, q: SemanticQuery, result: dict) -> str:
    rows, totals = result["rows"], result["totals"] or {}
    m = q.metrics[0]
    metric = model.metrics[m]
    mlabel, kind = metric["label"], metric["format"]
    when = f" {_when(q)}" if q.time_range else " across all available data"
    scope = _scope(model, q)

    if not rows or all(r.get(m) is None for r in rows):
        return f"I couldn't find any data for {mlabel.lower()}{scope}{when}. Try a wider time range or fewer filters."

    # Single number
    if not q.dimensions and not q.time_grain:
        r = rows[0]
        parts = [f"{model.metrics[x]['label']} {_agree(_verb(q), model.metrics[x]['label'])} "
                 f"{fmt(r[x], model.metrics[x]['format'])}" for x in q.metrics]
        text = _join(parts) + f"{scope}{when}."
        if q.compare:
            prev_label = "the same period last year" if q.compare == "previous_year" else "the previous period"
            ch = r.get(f"{m}__change")
            if ch is not None:
                text += f" That's {metric_change(model, m, ch)} from {fmt(r.get(f'{m}__prev'), kind)} in {prev_label}."
            else:
                text += f" There's no data for {prev_label} to compare against."
        return _capital(text)

    # Trend
    if q.time_grain:
        if q.dimensions:
            dim = q.dimensions[0]
            by_member: dict = {}
            for r in rows:
                by_member[r[dim]] = by_member.get(r[dim], 0) + (r[m] or 0)
            leader = max(by_member, key=by_member.get)
            total = totals.get(m)
            if not metric.get("additive"):
                # Summing a ratio across periods is meaningless: compare members in the latest period instead.
                latest = max(r["period"] for r in rows)
                last = {r[dim]: r[m] for r in rows if r["period"] == latest and r[m] is not None}
                if not last:
                    return f"No valid {mlabel.lower()} values exist in the latest period ({latest})."
                top = max(last, key=last.get)
                span_label = q.time_range.label if q.time_range and q.time_range.label else "the whole period"
                return _capital(
                    f"{q.time_grain.capitalize()}ly {mlabel.lower()} across {len(by_member)} "
                    f"{model.dimensions[dim].get('plural', dim)}{scope}{when}. In {latest}, {top} is highest at "
                    f"{fmt(last[top], kind)}."
                    # The total covers the whole range, not the latest period: say which period it is for.
                    + (f" Over {_mid(span_label)}, overall {mlabel.lower()} is {fmt(total, kind)}."
                       if total is not None else "")
                )
            return _capital(
                f"{q.time_grain.capitalize()}ly {mlabel.lower()} across {len(by_member)} "
                f"{model.dimensions[dim].get('plural', dim)}{scope}{when}"
                + (f" totals {fmt(total, kind)}" if total is not None and metric.get("additive") else "")
                + f". {leader} contributes the most"
                + (f" ({fmt(by_member[leader], kind)})." if metric.get("additive") else ".")
            )
        series = [r for r in rows if r.get(m) is not None]
        in_progress = series[-1]["period"] == _current_bucket(q) and len(series) > 2
        complete = series[:-1] if in_progress else series
        first, last = complete[0], complete[-1]
        peak = max(complete, key=lambda r: r[m])
        low = min(complete, key=lambda r: r[m])
        if model.is_percent(m):
            delta = metric_change(model, m, last[m] - first[m])
        else:
            delta = change_phrase((last[m] - first[m]) / abs(first[m])) if first[m] else ""
        text = (f"{mlabel} went from {fmt(first[m], kind)} in {first['period']} to {fmt(last[m], kind)} "
                f"in {last['period']}" + (f" ({delta})" if delta else "") + f"{scope}. ")
        text += f"The peak was {peak['period']} at {fmt(peak[m], kind)}"
        text += f" and the low was {low['period']} at {fmt(low[m], kind)}." if low is not peak else "."
        if in_progress:
            text += f" {series[-1]['period']} is still in progress at {fmt(series[-1][m], kind)} so far."
        return _capital(text)

    if result.get("ranked"):
        return _ranked_answer(model, q, result, scope, when)

    # Breakdown / ranking
    dim = q.dimensions[0]
    dlabel = model.dimensions[dim]["label"]
    plural = model.dimensions[dim].get("plural", dlabel.lower() + "s")
    ordered = sorted([r for r in rows if r.get(m) is not None], key=lambda r: r[m], reverse=q.order_dir != "asc")
    top = ordered[0]
    total = totals.get(m)
    share = lambda r: (f" ({r[m] / total * 100:.0f}% of the total)"
                       if metric.get("additive") and total else "")
    label = lambda r: " / ".join(str(r[d]) for d in q.dimensions)
    if len(ordered) == 1 and not q.compare:  # one group ("just Cloud"): say the number, not a one-row ranking
        return _capital(f"{mlabel} {_agree(_verb(q), mlabel)} {fmt(top[m], kind)} for {label(top)}"
                        f"{_scope(model, q, skip=[d for d in q.dimensions])}{when}.")
    # Groups with none (Bench / internal earns no revenue) are named apart, not ranked as "the bottom"
    zero = [r for r in ordered if r[m] == 0] if metric.get("additive") and q.order_dir != "asc" else []
    if zero and len(ordered) - len(zero) >= 1:
        ordered = [r for r in ordered if r[m] != 0]
    lead_word = "is lowest" if q.order_dir == "asc" else "leads"
    amount = (f"a {mlabel.lower()} of {fmt(top[m], kind)}" if _is_count(metric) and not mlabel.endswith("s")
              else f"{fmt(top[m], kind)} {mlabel.lower()}")  # "a headcount of 3", not "3 headcount"
    text = f"{label(top)} {lead_word} with {amount}{share(top)}{scope}{when}."
    if len(ordered) > 1:
        second = ordered[1]
        text += f" Next is {label(second)} at {fmt(second[m], kind)}"
        if len(ordered) > 2:
            tail = ordered[-1]
            text += f", and {label(tail)} is at the {'top' if q.order_dir == 'asc' else 'bottom'} with {fmt(tail[m], kind)}"
        text += "."
    if zero and not q.limit:
        text += f" {_join([label(r) for r in zero])} had none."
    if q.compare:
        movers = [r for r in ordered if r.get(f"{m}__change") is not None]
        if movers:
            best = max(movers, key=lambda r: r[f"{m}__change"])
            worst = min(movers, key=lambda r: r[f"{m}__change"])
            text += f" Biggest gain: {label(best)} ({metric_change(model, m, best[f'{m}__change'])})."
            if worst is not best:
                text += f" Weakest: {label(worst)} ({metric_change(model, m, worst[f'{m}__change'])})."
        if totals.get(f"{m}__change") is not None:
            text += f" Overall {mlabel.lower()} is {metric_change(model, m, totals[f'{m}__change'])}."
    elif not q.limit and (len(q.metrics) > 1 or len(q.dimensions) > 1) and totals:
        text += _overall(model, q, rows, totals)
    elif total is not None and len(q.dimensions) == 1 and not q.limit:
        if metric.get("additive"):
            text += f" Across the {len(ordered) + len(zero)} displayed {plural}, the total is {fmt(total, kind)}."
        else:
            text += f" Across the {len(ordered)} displayed {plural}, overall {mlabel.lower()} is {fmt(total, kind)}."
    elif q.limit and total is not None and metric.get("additive"):
        covered = sum(r[m] for r in ordered)
        text += f" These {len(ordered)} account for {covered / total * 100:.0f}% of {mlabel.lower()}."
    return _capital(text)


def _ranked_answer(model: SemanticModel, q: SemanticQuery, result: dict, scope: str, when: str) -> str:
    """Top N of one group, each split by the others: name the ranked members, not row combinations."""
    rk = result["ranked"]
    rd, m = rk["dimension"], rk["metric"]
    metric = model.metrics[m]
    kind, mlabel = metric["format"], metric["label"].lower()
    plural = model.dimensions[rd].get("plural", rd)
    top = [r for r in rk["rows"] if r.get(m) is not None]
    if not top:
        return f"I couldn't find any data for {mlabel}{scope}{when}. Try a wider time range or fewer filters."
    total = rk.get("total")
    share = lambda v: f" ({v / total * 100:.0f}% of the total)" if metric.get("additive") and total else ""
    word = "Bottom" if q.order_dir == "asc" else "Top"
    text = (f"{word} {len(top)} {plural} by {mlabel}{scope}{when}: {top[0][rd]} "
            f"{'is lowest' if q.order_dir == 'asc' else 'leads'} with {fmt(top[0][m], kind)}{share(top[0][m])}.")
    if len(top) > 1:
        rest = ", ".join(f"{r[rd]} ({fmt(r[m], kind)})" for r in top[1:])
        text += f" Then {rest}."
    others = [model.dimensions[d]["label"].lower() for d in q.dimensions if d != rd]
    text += f" The table splits each by {_join(others)}."
    if metric.get("additive") and total:
        covered = sum(r[m] for r in top)
        text += f" Together they account for {covered / total * 100:.0f}% of {mlabel}."
    if q.compare:
        text += _ranked_change(model, q, result, rd, m)
    return _capital(text)


def _ranked_change(model: SemanticModel, q: SemanticQuery, result: dict, rd: str, m: str) -> str:
    """How the ranked members moved against the comparison period (same members, not last period's top N)."""
    kind, mlabel = model.metrics[m]["format"], model.metrics[m]["label"].lower()
    totals = result.get("totals") or {}
    prev_label = "the same period last year" if q.compare == "previous_year" else "the previous period"
    together = "together they're" if len(result["ranked"]["rows"]) > 1 else "it's"
    if totals.get(f"{m}__change") is None:
        return f" There's no {mlabel} in {prev_label} to compare against."
    text = (f" Against {prev_label}, {together} {metric_change(model, m, totals[f'{m}__change'])} "
            f"(from {fmt(totals.get(f'{m}__prev'), kind)}).")
    if not model.metrics[m].get("additive"):
        return text  # a ratio can't be added up per member from the split rows
    now, before = {}, {}
    for r in result["rows"]:
        now[r[rd]] = now.get(r[rd], 0) + (r.get(m) or 0)
        before[r[rd]] = before.get(r[rd], 0) + (r.get(f"{m}__prev") or 0)
    moves = {k: now[k] / before[k] - 1 for k in now if before.get(k)}
    if len(moves) > 1:
        best, worst = max(moves, key=moves.get), min(moves, key=moves.get)
        text += f" {best} moved most ({metric_change(model, m, moves[best])})"
        text += f"; {worst} moved least ({metric_change(model, m, moves[worst])})." if worst != best else "."
    new = [k for k in now if not before.get(k)]
    if new:
        text += f" {_join(new)} had no {mlabel} in {prev_label}."
    return text


def _overall(model: SemanticModel, q: SemanticQuery, rows: list, totals: dict) -> str:
    """One line with every metric for the whole selection, so the totals aren't left to adding up rows."""
    parts, notes = [], []
    for x in q.metrics:
        if totals.get(x) is None:
            continue
        metric = model.metrics[x]
        verb = {"is": "are", "was": "were"}[_verb(q)] if metric["label"].endswith("s") else _verb(q)
        parts.append(f"{metric['label'].lower()} {verb} {fmt(totals[x], metric['format'])}")
        row_sum = sum(r.get(x) or 0 for r in rows)
        if _is_count(metric) and row_sum > totals[x]:
            notes.append(f" The rows add up to {fmt(row_sum, metric['format'])} because some appear in more than one "
                         f"row; overall {metric['label'].lower()} counts each one once.")
    if not parts:
        return ""
    return f" Overall, {_join(parts)}." + "".join(notes)


def _is_count(metric: dict) -> bool:
    """A distinct count: per-row values overlap, so they can't be added up."""
    return "count(distinct" in metric.get("sql", "").lower()


def suggestions(model: SemanticModel, q: SemanticQuery) -> list:
    """Next questions a leader might ask; each is a one-click custom breakdown."""
    out = []
    used = set(q.dimensions) | {f.dimension for f in q.filters}
    for d in model.dimensions.values():
        if d["name"] not in used:
            out.append({"label": f"Break down by {d['label'].lower()}",
                        "patch": {"dimensions": [d["name"]], "time_grain": None}})
    if not q.time_grain:
        out.append({"label": "Show as a monthly trend", "patch": {"time_grain": "month", "compare": None}})
    if q.time_range and not q.time_grain:
        out.insert(0, {"label": f"Why did {model.metrics[q.metrics[0]]['label'].lower()} change?",
                       "patch": {"explain": True, "compare": q.compare or "previous_period", "dimensions": []}})
    if not q.compare and q.time_range and not q.time_grain:
        out.append({"label": "Compare with previous period", "patch": {"compare": "previous_period"}})
        out.append({"label": "Compare with last year", "patch": {"compare": "previous_year"}})
    return out[:7]


def _verb(q: SemanticQuery) -> str:
    if q.time_range and q.time_range.label.lower().startswith(("this", "today", "year to", "quarter to", "month to")):
        return "is"
    return "was" if q.time_range else "is"


def _agree(verb: str, label: str) -> str:
    """ "Leave days were", "Revenue was": the verb follows the measure's own label."""
    plural = label.lower().endswith(("days", "hours", "bookings", "employees", "people", "records", "orders", "sales"))
    return {"was": "were", "is": "are"}.get(verb, verb) if plural and not label.lower().startswith("number of") else verb


def _when(q: SemanticQuery) -> str:
    label = q.time_range.label
    if " to " in label and not label.startswith(("Last", "This", "Next", "Year to", "Quarter to", "Month to")):
        return f"from {label}"  # "from Aug 2026 to Oct 2026"
    if label.startswith(("Week of", "Next")):
        return label[:1].lower() + label[1:] if label.startswith("Next") else f"in the {label[:1].lower() + label[1:]}"
    if label[:1].isdigit() or label.startswith(("Q", "H1 ", "H2 ", "FY", "Jan ", "Feb ", "Mar ", "Apr ", "Jun ", "Jul ",
                                                 "Aug ", "Sep ", "Oct ", "Nov ", "Dec ", "January", "February", "March", "April", "May", "June", "July",
                                                 "August", "September", "October", "November", "December")):
        return f"in {label}"
    if label.startswith(("Since", "Last", "This", "Today", "Yesterday", "Year to", "Quarter to", "Month to")):
        return label.lower()
    if label == "All time":
        return "across all time"
    return f"for {label.lower()}" if label else f"from {q.time_range.start} to {q.time_range.end}"


FLAG_WORDS = {"yes", "no", "y", "n", "true", "false", "-", "n/a", "na", "none", "0", "1"}


def _scope(model: SemanticModel, q: SemanticQuery, skip: list | None = None) -> str:
    if not q.filters:
        return ""
    parts = []
    for f in q.filters:
        if skip and f.dimension in skip and f.op == "in":
            continue  # already named as the group
        vals = " and ".join(map(str, f.values))
        if all(str(v).strip().lower() in FLAG_WORDS for v in f.values):  # "for No" says nothing: name the column
            vals = f"{model.dimensions[f.dimension]['label']} = {vals}" if f.dimension in model.dimensions else vals
        parts.append(f"excluding {vals}" if f.op == "not_in" else f"for {vals}")
    return " " + ", ".join(parts)


def _current_bucket(q: SemanticQuery):
    import datetime as dt
    t = dt.date.today()
    return {"month": t.strftime("%Y-%m"), "year": t.strftime("%Y"),
            "quarter": f"{t.year}-Q{(t.month + 2) // 3}", "day": t.isoformat(),
            "week": t.strftime("%Y-W%W")}.get(q.time_grain)


def _join(parts: list) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _mid(label: str) -> str:
    """A period label inside a sentence: "Last 12 months" -> "the last 12 months", "Q3 2026" unchanged."""
    first = label.split(" ", 1)[0]
    if first in ("Last", "This", "Next", "Year", "Month", "Quarter", "Same"):
        return "the " + label[:1].lower() + label[1:] if first in ("Last", "Next") else label[:1].lower() + label[1:]
    return label


def _capital(s: str) -> str:
    return s[:1].upper() + s[1:]
