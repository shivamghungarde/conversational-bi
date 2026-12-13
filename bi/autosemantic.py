"""Draft a semantic model from a table's columns, so a CSV/Excel file is askable immediately.

The draft is saved next to the file as `<name>.semantic.json`; edit labels,
synonyms and metric definitions there and it is picked up on the next start.
"""
from __future__ import annotations

import re

CURRENCY = re.compile(r"revenue|sales|amount|cost|price|value|fee|income|spend|margin_amt|profit|billing|invoice|usd|eur|gbp|inr")
PERCENT = re.compile(r"pct|percent|ratio|util|share|margin_pct|_%")
ID_LIKE = re.compile(r"(^|_)(id|code|key|number|no|num)$")
ABSENCE = r"leave|absence|holiday|vacation|pto|time off|sick"
PEOPLE = re.compile(r"^(employee|emp|staff|person|people|worker|member|resource|consultant|associate|user)s?$")
# Words in a file name that say what kind of file it is, not what it is about ("Team Leave Tracker" is about leave).
FILE_WORDS = set("""team tracker tracking track log logs register data dataset report sheet sheets list export file master
schedule plan planner planning calendar record records our the all and of for by extract dump summary overview new
final copy latest current v""".split())


def _words(label: str) -> str:
    return re.sub(r"[_\s]+", " ", label).strip().lower()


def _plural(word: str) -> str:
    if word.endswith("y") and not word.endswith(("ay", "ey", "oy")):
        return word[:-1] + "ies"
    return word + ("es" if word.endswith(("s", "x", "ch", "sh")) else "s")


def subject_of(label: str, span: dict | None = None) -> str | None:
    """What the rows are about: "leave" for "Team Leave Tracker Dec26-Mar27" or for a Leave Start/Leave End pair."""
    if span and span.get("subject"):
        return span["subject"]
    for word in re.findall(r"[a-z]+", re.sub(r"\S*\d\S*", " ", label.lower())):
        if word not in FILE_WORDS and len(word) > 2:
            return word
    return None


def infer(table: str, columns: list, label: str, row_count: int, span: dict | None = None) -> dict:
    """`span` (from sources.find_span) means the rows are bookings from a start to an end date; the model then reads
    the per-day table, so a booking counts in every month it covers and "who is off on 5 January" can be asked."""
    alias = "t"
    metrics, dimensions = [], []
    time_dim = None
    subject = subject_of(label, span)
    if span:
        labels = {c["name"]: c["label"] for c in columns}
        span = dict(span, start=labels.get(span["start"], span["start"]), end=labels.get(span["end"], span["end"]))
        time_dim = {"name": span["day"], "label": "Day", "sql": f'{alias}."{span["day"]}"', "default_grain": "month",
                    "description": f"Each working day from {span['start']} to {span['end']}."}
    for c in columns:
        c = dict(c, label=re.sub(r"\s*[\(\[][^)\]]*[\)\]]", "", c["label"]).strip() or c["label"])  # "Revenue ($)"
        name, words = c["name"], _words(c["label"])
        col = f'{alias}."{name}"'
        if c["type"] == "date":
            if span:
                continue
            # First date column wins, unless an earlier one isn't named like a date ("Order Date" beats "Ship Date").
            if time_dim is None or ("date" in name and "date" not in time_dim["name"]):
                time_dim = {"name": name, "label": c["label"], "sql": col, "default_grain": "month"}
            continue
        if c["type"] == "number" and not ID_LIKE.search(name):
            currency = c.get("currency")
            fmt = (f"currency_{currency}" if currency and currency != "USD" else "currency") if currency or CURRENCY.search(name) else "number"
            if re.search(r"(?:bill|hourly|unit|daily|cost)_?(?:rate|price)$|^price$", name):
                metrics.append({"name": name, "label": c["label"], "sql": f"AVG({col})",
                                "format": "currency" if not currency else ("currency" if currency == "USD" else f"currency_{currency}"),
                                "additive": False, "description": "Unweighted average; confirm the weighting before business use.",
                                "synonyms": [words, f"average {words}"]})
                continue
            if c.get("percent") or PERCENT.search(name):
                metrics.append({"name": name, "label": c["label"], "sql": f"AVG({col})", "format": "percent",
                                "additive": False, "description": f"Average of {c['label']}.",
                                "synonyms": [words, f"average {words}", f"avg {words}"]})
                continue
            if span:  # a per-booking number, spread evenly over the booking's days so totals still add up
                metrics.append({"name": name, "label": c["label"], "sql": f'SUM({col} * {alias}."_share")',
                                "format": fmt, "additive": True,
                                "description": f"Total of {c['label']}, spread evenly over each row's working days.",
                                "synonyms": [words, f"total {words}"]})
                continue
            metrics.append({"name": name, "label": c["label"], "sql": f"SUM({col})", "format": fmt,
                            "additive": True, "description": f"Total of {c['label']}.",
                            "synonyms": [words, f"total {words}"]})
            continue
        # text (or id-like numbers): a dimension if it groups rows, a distinct count otherwise
        grouped = bool(c["distinct"] and (c["distinct"] <= 500 or c["distinct"] <= row_count * 0.5))
        if grouped:
            dimensions.append({"name": name, "label": c["label"], "plural": _plural(words), "sql": col,
                               "join": None, "synonyms": [words, _plural(words)]})
        if ID_LIKE.search(name) or c["distinct"] > 500:
            base = re.sub(ID_LIKE, "", name).strip("_") or name
            synonyms = [f"number of {_words(base)}s", f"{_words(base)} count", f"how many {_words(base)}s"]
            if PEOPLE.match(base):
                synonyms += ["people", "number of people", "how many people", "headcount", "head count", "staff"]
            metrics.append({"name": f"distinct_{name}", "label": f"Number of {_words(base)}s",
                            "sql": f"COUNT(DISTINCT {col})", "format": "number", "additive": False,
                            "description": f"Distinct values of {c['label']}.", "synonyms": synonyms,
                            # "orders and customers by region" counts this column instead of grouping by it
                            **({"counts": name} if grouped else {})})

    _name_the_counted(metrics, dimensions, columns)
    _short_names(dimensions, columns)
    if span:
        what = subject or "booked"
        person = next((c["name"] for c in columns if ID_LIKE.search(c["name"])
                       and PEOPLE.match(re.sub(ID_LIKE, "", c["name"]).strip("_"))), None)
        # Two bookings for one person on the same day (a duplicate, or a correction kept beside the original) are
        # still one day off: count each person's days once.
        days_sql = (f'COUNT(DISTINCT CASE WHEN {alias}."_days" = 1 THEN {alias}."{person}" || \'|\' || '
                    f'{alias}."{span["day"]}" END)' if person else f'SUM({alias}."_days")')
        metrics.insert(0, {"name": "days", "label": f"{what.capitalize()} days", "sql": days_sql,
                           "format": "number", "additive": not person,
                           "description": f"Working days (Mon-Fri) from {span['start']} to {span['end']}, counted on "
                                          "each day they cover" + (", once per person per day." if person else "."),
                           "synonyms": list(dict.fromkeys(["days", "number of days", "how many days",
                                                           f"{what} days", f"days of {what}", f"days on {what}",
                                                           f"days {what}", "days off"]
                                                          + ([what, f"on {what}", f"off on {what}"] if subject else [])
                                                          + (["off", "away", "absent", "out of office", "time off"]
                                                             if re.search(ABSENCE, what) else [])))})
        noun = f"{subject} bookings" if subject else "bookings"
        metrics.append({"name": "row_count", "label": noun.capitalize(), "sql": f'COUNT(DISTINCT {alias}."_row")',
                        "format": "number", "additive": False, "description": "Number of rows in the file.",
                        "synonyms": list(dict.fromkeys([noun, "bookings", "requests", f"{subject or 'booking'} requests",
                                                        "records", "rows", "entries", "number of bookings",
                                                        "number of records", "count"]))})
    else:
        metrics.append({"name": "row_count", "label": "Records", "sql": "COUNT(*)", "format": "number",
                        "additive": True, "description": "Number of rows.",
                        "synonyms": ["records", "rows", "record count", "entries", "number of records", "count"]})
    names = {m["name"] for m in metrics}
    # Utilization-shaped data: billable vs available/capacity hours becomes a governed ratio metric.
    billable = next((n for n in names if "billable" in n and "non" not in n), None)
    capacity = next((n for n in names if "available" in n or "capacity" in n), None)
    if billable and capacity:
        b = next(m for m in metrics if m["name"] == billable)
        a = next(m for m in metrics if m["name"] == capacity)
        metrics.insert(0, {"name": "utilization", "label": "Utilization",
                           "sql": f"{b['sql']} * 1.0 / NULLIF({a['sql']}, 0)", "format": "percent",
                           "additive": False, "ratio": {"numerator": billable, "denominator": capacity},
                           "description": f"{b['label']} as a share of {a['label']}.",
                           "synonyms": ["utilization", "utilisation", "utilization rate", "billability",
                                        "chargeability"]})

    featured = [m["name"] for m in metrics if m["name"] != "row_count"][:4] or ["row_count"]
    return {
        "name": table,
        "label": label,
        "description": f"Draft model from {label}. Review aggregation, units and date field before business use.",
        "draft": True,
        "base_table": f'"{span["table"] if span else table}"',
        "base_alias": alias,
        "joins": {},
        "time_dimension": time_dim,
        "featured_metrics": featured,
        "metrics": metrics,
        "dimensions": dimensions,
        "ambiguous_terms": {},
        "sample_queries": sample_questions(metrics, dimensions, time_dim),
    }


def _name_the_counted(metrics: list, dimensions: list, columns: list) -> None:
    """An Employee ID beside an Employee Name: "who" and "which employees" should list names, not IDs."""
    dims = {d["name"]: d for d in dimensions}
    for m in metrics:
        counted = m.get("counts")
        if not counted or not ID_LIKE.search(counted):
            continue
        base = re.sub(ID_LIKE, "", counted).strip("_")
        named = next((n for n in (f"{base}_name", f"{base}_full_name", "name", "full_name") if n in dims), None)
        if named and dims[named]:
            m["counts"] = named
            words = _words(base)
            dims[named]["synonyms"] = list(dict.fromkeys(dims[named]["synonyms"] + [words, _plural(words)]))


def _short_names(dimensions: list, columns: list) -> None:
    """"Current Project" is also asked about as "project": give the last word to the one breakdown it can mean."""
    distinct = {c["name"]: c.get("distinct") or 0 for c in columns}
    taken = {s for d in dimensions for s in d["synonyms"]}
    by_word: dict = {}
    for d in dimensions:
        words = _words(d["label"]).split()
        if len(words) > 1 and len(words[-1]) > 2 and not words[-1].endswith("ed"):  # not "Backfill Arranged"
            by_word.setdefault(words[-1], []).append(d)
    for word, ds in by_word.items():
        best = max(ds, key=lambda d: distinct.get(d["name"], 0))
        if word in taken or distinct.get(best["name"], 0) <= 2:  # a Yes/No flag is not what "project" means
            continue
        best["synonyms"] += [word, _plural(word)]


def sample_questions(metrics: list, dimensions: list, time_dim) -> list:
    ms = [m for m in metrics if m["name"] != "row_count"] or metrics
    ds = dimensions or []
    qs = []
    m0 = ms[0]["label"]
    if ds:
        qs.append(f"{m0} by {ds[0]['label'].lower()}")
        qs.append(f"Top 5 {ds[0]['plural']} by {m0.lower()}")
    if time_dim:
        qs.append(f"Monthly {m0.lower()} trend")
        qs.append(f"What was {m0.lower()} last month?")
        qs.append(f"Why did {m0.lower()} change last month?")
    if len(ms) > 1 and len(ds) > 1:
        qs.append(f"{ms[1]['label']} by {ds[1]['label'].lower()}")
    if len(ds) > 2:
        qs.append(f"{m0} by {ds[2]['label'].lower()}")
    qs.append("How many records are there?")
    return qs


STATUS = re.compile(r"(^|_)(status|approval|approval_status|state)$")


def status_defaults(spec: dict, values_of) -> list:
    """Bookings with a status column (Approved / Pending / Rejected) count approved rows unless the question asks
    otherwise. `values_of(dimension)` returns that dimension's distinct values. Returns default_filters entries."""
    for d in spec.get("dimensions", []):
        if not STATUS.search(d["name"]):
            continue
        approved = [v for v in values_of(d["name"]) if str(v).strip().lower() == "approved"]
        if approved:
            return [{"dimension": d["name"], "values": approved,
                     "note": f"Counting {approved[0]} only ({d['label']}). Ask for “all statuses”, or name a "
                             "status, to include others."}]
    return []
