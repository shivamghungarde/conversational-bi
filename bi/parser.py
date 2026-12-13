"""Rule-based interpreter: plain English -> SemanticQuery, in about a millisecond, fully on-premises.

It handles the bulk of everyday business questions (metric by dimension, time
ranges, top-N, trends, comparisons, filters, follow-ups, "why" questions).
When a question is ambiguous it does not guess: it reports the ambiguity so
the engine can ask the user a clarifying question.
"""
from __future__ import annotations

import calendar
import copy
import datetime as dt
import re
from dataclasses import dataclass, field

from .semantic import Filter, SemanticModel, SemanticQuery, TimeRange, shift_range

MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
MONTHS.update({name.lower(): i for i, name in enumerate(calendar.month_abbr) if name})
MONTHS["sept"] = 9


class BadPeriod(ValueError):
    """A period that doesn't exist ("29 February 2026"): asked about, never silently moved to a nearby date."""
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15, "twenty": 20}
FOLLOW_UP_CUES = ("and ", "now ", "what about", "how about", "only ", "just ", "same ", "instead",
                  "also ", "then ", "break", "split", "drill", "filter", "exclude", "excluding",
                  "except", "without", "but ", "by ", "show it", "make it", "vs", "versus",
                  "compare", "compared", "why")
NEGATIONS = ("excluding", "except", "without", "not", "exclude", "other than", "minus", "ex")
EXPLAIN_PATTERN = re.compile(
    r"\b(why|what drove|what drives|what caused|what causes|what is driving|what's driving|drivers? of|"
    r"driving|reasons? for|reason|root cause|explain|how come|what happened|what changed|"
    r"how did (?:it|this|that|we)? ?(?:happen|change)|contribut\w*|attribut\w*)\b")
DOWN_WORDS = re.compile(r"\b(drop|dropped|fall|fell|decline|declined|decrease|decreased|down|dip|dipped|lower|"
                        r"worse|slump|slumped|shrink|shrank|lost|reduce|reduced)\b")
UP_WORDS = re.compile(r"\b(rise|rose|increase|increased|grow|grew|up|jump|jumped|higher|better|improve|"
                      r"improved|gain|gained|spike|spiked)\b")
RANK_LOW = r"\b(?:lowest|least|worst|bottom|smallest|weakest|fewest)\b"
RANK_HIGH = r"\b(?:highest|most|best|top|largest|biggest|strongest)\b"
ALL_TIME = re.compile(r"\b(?:all[ -]time|ever|across all (?:available )?data|over all (?:available )?data|"
                      r"since (?:the start|records began))\b")
ABSENT_CONCEPTS = [
    (r"\b(?:budgets?|budgeted|budget variance|variance to budget|vs budget|against budget)\b",
     "There's no budget data in {label} yet, so I can't answer budget questions. I haven't answered with another "
     "measure in its place."),
    (r"\b(?:forecasts?|forecasted|forecasting|predict(?:ed|ion|ions)?|projections?|projected)\b",
     "I only report recorded data, so I can't forecast. A trend shows the direction so far, for example "
     "“monthly {example} trend”."),
    (r"\b(?:targets?|quota|quotas|goals?)\b",
     "There are no targets in {label} yet, so I can't compare against them. I haven't answered with another "
     "measure in its place."),
]
VAGUE_TIME = re.compile(r"\b(recently|recent|lately|of late|these days|nowadays)\b")


@dataclass
class Interpretation:
    query: SemanticQuery
    confidence: float
    notes: list = field(default_factory=list)        # human-readable reasons, shown in the UI
    follow_up: bool = False
    matched: dict = field(default_factory=dict)
    ambiguities: list = field(default_factory=list)  # each: {"kind", "term"?, "options"}
    claimed_direction: str | None = None              # "up"/"down" if the question asserts one
    unread: list = field(default_factory=list)       # words the rules couldn't place


def normalize(text: str) -> str:
    text = str(text).lower().replace("&", " and ").replace("'s", "")
    text = re.sub(r"[^\w%\-\s']", " ", text)
    return " " + re.sub(r"\s+", " ", text).strip() + " "


def _month_start(d: dt.date) -> dt.date:
    return d.replace(day=1)


def _add_months(d: dt.date, n: int) -> dt.date:
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    return dt.date(y, m + 1, 1)


def _quarter_start(d: dt.date) -> dt.date:
    return dt.date(d.year, 3 * ((d.month - 1) // 3) + 1, 1)


VAGUE_COUNTS = {"few": 3, "a few": 3, "several": 3, "couple": 2, "couple of": 2, "a couple of": 2}
VAGUE_COUNT = re.compile(r"\b(?:few|several|couple)\b")
LOOKS_BACK = re.compile(r"^(?:in\s+|over\s+)?(?:the\s+)?(?:last|past|previous|prior|trailing)\b")


def _num(token: str) -> int | None:
    if token.isdigit():
        return int(token)
    return NUMBER_WORDS.get(token, VAGUE_COUNTS.get(token))


def data_anchor(today: dt.date, coverage: tuple | None) -> dt.date:
    """Where "now" is for data that stopped before today: the day after it ends, or the next month's first day when it
    ends in the last days of a month (so that month counts as complete)."""
    if not coverage or not coverage[1]:
        return today
    end = dt.date.fromisoformat(str(coverage[1])[:10])
    if end >= today:
        return today
    month_end = _add_months(end.replace(day=1), 1)
    return min(today, month_end if (month_end - end).days <= 3 else end + dt.timedelta(days=1))


def _months_label(tr: TimeRange) -> str:
    first, last = dt.date.fromisoformat(tr.start), dt.date.fromisoformat(tr.end) - dt.timedelta(days=1)
    if first.day == 1 and (last + dt.timedelta(days=1)).day == 1:
        if (first.year, first.month) == (last.year, last.month):
            return f"{first:%B %Y}"
        return f"{first:%b %Y} to {last:%b %Y}"
    return f"{first.day} {first:%b %Y} to {last.day} {last:%b %Y}"


def parse_time(text: str, today: dt.date, coverage: tuple | None = None) -> tuple:
    """Find a time phrase. Returns (TimeRange | None, matched_span_text | None).

    `coverage` is the (first, last) date in the data. A month or quarter named without a year is the latest one that
    has started, unless only another year's is in the data: a leave plan for next spring reads "January" as next
    January. "Last 3 months" counts back from today, unless that period starts after the data ends: then it counts
    back from the end of the data and the label says which months those are."""
    found, span = _parse_time(text, today, coverage)
    if found and LOOKS_BACK.search(span) and coverage and coverage[1] and found.start > str(coverage[1])[:10]:
        anchor = data_anchor(today, coverage)
        found, span = _parse_time(text, anchor, coverage)
        found = TimeRange(found.start, found.end, f"{_months_label(found)}, the latest in the data")
    return found, span


def _parse_time(text: str, today: dt.date, coverage: tuple | None) -> tuple:
    tomorrow = today + dt.timedelta(days=1)
    t = text
    num = r"(\d+|" + "|".join(list(NUMBER_WORDS) + sorted(VAGUE_COUNTS, key=len, reverse=True)) + r")"
    month = "(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + ")"
    year_of = lambda start_of, length: _year_in_data(start_of, length, today, coverage)
    patterns = [
        # A week by one of its days: "week of 21 December 2026", "week commencing 4 Jan"
        (rf"\bweek\s+(?:of|commencing|beginning|starting)\s+(?:the\s+)?(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{month}"
         rf"(?:\s+((?:19|20)\d{{2}}))?\b",
         lambda m: _week_of(_day_range(int(m.group(1)), MONTHS[m.group(2)], m.group(3), year_of))),
        # One day: "24 December", "on 5 jan 2027", "December 24th"
        (rf"\b(?:on\s+)?(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{month}(?:\s+((?:19|20)\d{{2}}))?\b",
         lambda m: _day_range(int(m.group(1)), MONTHS[m.group(2)], m.group(3), year_of)),
        (rf"\b(?:on\s+)?{month}\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+((?:19|20)\d{{2}}))?\b(?!\s*(?:days?|weeks?|months?))",
         lambda m: _day_range(int(m.group(2)), MONTHS[m.group(1)], m.group(3), year_of)),
        (rf"\b(?:last|past|previous|trailing)\s+{num}\s+days?\b",
         lambda m: TimeRange((tomorrow - dt.timedelta(days=_num(m.group(1)))).isoformat(), tomorrow.isoformat(),
                             f"Last {_num(m.group(1))} days")),
        (rf"\b(?:last|past|previous|trailing)\s+{num}\s+weeks?\b",
         lambda m: TimeRange((tomorrow - dt.timedelta(weeks=_num(m.group(1)))).isoformat(), tomorrow.isoformat(),
                             f"Last {_num(m.group(1))} weeks")),
        (rf"\b(?:last|past|previous|trailing)\s+{num}\s+months?\b",
         lambda m: TimeRange(_add_months(_month_start(today), -_num(m.group(1))).isoformat(),
                             _month_start(today).isoformat(), f"Last {_num(m.group(1))} full months")),
        (rf"\b(?:last|past|previous|trailing)\s+{num}\s+quarters?\b",
         lambda m: TimeRange(_add_months(_quarter_start(today), -3 * _num(m.group(1))).isoformat(),
                             _quarter_start(today).isoformat(), f"Last {_num(m.group(1))} full quarters")),
        (rf"\b(?:last|past|previous|trailing)\s+{num}\s+years?\b",
         lambda m: TimeRange(dt.date(today.year - _num(m.group(1)), 1, 1).isoformat(),
                             dt.date(today.year, 1, 1).isoformat(), f"Last {_num(m.group(1))} full years")),
        (r"\b(?:ytd|year to date|this year so far|so far this year)\b",
         lambda m: TimeRange(dt.date(today.year, 1, 1).isoformat(), tomorrow.isoformat(), "Year to date")),
        (r"\b(?:qtd|quarter to date)\b",
         lambda m: TimeRange(_quarter_start(today).isoformat(), tomorrow.isoformat(), "Quarter to date")),
        (r"\b(?:mtd|month to date)\b",
         lambda m: TimeRange(_month_start(today).isoformat(), tomorrow.isoformat(), "Month to date")),
        (r"\btoday\b", lambda m: TimeRange(today.isoformat(), tomorrow.isoformat(), "Today")),
        (r"\byesterday\b",
         lambda m: TimeRange((today - dt.timedelta(days=1)).isoformat(), today.isoformat(), "Yesterday")),
        (r"\b(?:this|current)\s+week\b",
         lambda m: TimeRange((today - dt.timedelta(days=today.weekday())).isoformat(), tomorrow.isoformat(),
                             "This week")),
        (r"\b(?:last|previous|prior)\s+week\b",
         lambda m: TimeRange((today - dt.timedelta(days=today.weekday() + 7)).isoformat(),
                             (today - dt.timedelta(days=today.weekday())).isoformat(), "Last week")),
        # Ahead of today: leave plans, bookings, pipelines
        (rf"\b(?:next|coming|upcoming)\s+{num}\s+(days?|weeks?|months?)\b",
         lambda m: TimeRange(today.isoformat(), _ahead(today, _num(m.group(1)), m.group(2)).isoformat(),
                             f"Next {_num(m.group(1))} {m.group(2).rstrip('s')}s")),
        (r"\b(?:next|coming)\s+week\b",
         lambda m: TimeRange((today + dt.timedelta(days=7 - today.weekday())).isoformat(),
                             (today + dt.timedelta(days=14 - today.weekday())).isoformat(), "Next week")),
        (r"\b(?:next|coming)\s+month\b",
         lambda m: TimeRange(_add_months(_month_start(today), 1).isoformat(),
                             _add_months(_month_start(today), 2).isoformat(),
                             f"{_add_months(_month_start(today), 1):%B %Y}")),
        (r"\b(?:next|coming)\s+quarter\b",
         lambda m: _quarter_range((_add_months(_quarter_start(today), 3).month + 2) // 3,
                                  _add_months(_quarter_start(today), 3).year)),
        (r"\bnext\s+year\b",
         lambda m: TimeRange(dt.date(today.year + 1, 1, 1).isoformat(), dt.date(today.year + 2, 1, 1).isoformat(),
                             str(today.year + 1))),
        (r"\b(?:this|current)\s+month\b",
         lambda m: TimeRange(_month_start(today).isoformat(), tomorrow.isoformat(), "This month")),
        (r"\b(?:last|previous|prior)\s+month\b",
         lambda m: TimeRange(_add_months(_month_start(today), -1).isoformat(), _month_start(today).isoformat(),
                             "Last month")),
        (r"\b(?:this|current)\s+quarter\b",
         lambda m: TimeRange(_quarter_start(today).isoformat(), tomorrow.isoformat(), "This quarter")),
        (r"\b(?:last|previous|prior)\s+quarter\b",
         lambda m: TimeRange(_add_months(_quarter_start(today), -3).isoformat(), _quarter_start(today).isoformat(),
                             "Last quarter")),
        (r"\b(?:this|current)\s+year\b",
         lambda m: TimeRange(dt.date(today.year, 1, 1).isoformat(), tomorrow.isoformat(), "This year")),
        (r"\b(?:last|previous|prior)\s+year\b",
         lambda m: TimeRange(dt.date(today.year - 1, 1, 1).isoformat(), dt.date(today.year, 1, 1).isoformat(),
                             "Last year")),
        (r"\b(?:q([1-4])\s*(?:of\s*)?((?:19|20)\d{2})|((?:19|20)\d{2})\s*q([1-4]))\b",
         lambda m: _quarter_range(int(m.group(1) or m.group(4)), int(m.group(2) or m.group(3)))),
        # Half-years: "H1 2026", "2026 H2", "first half of 2026", "H1" (the latest that has started)
        (r"\b(?:h([12])|(first|second|1st|2nd)\s+half)(?:\s+(?:of\s+)?((?:19|20)\d{2}))?\b|\b((?:19|20)\d{2})\s*h([12])\b",
         lambda m: _half_range(_half_of(m), int(m.group(3) or m.group(4)) if (m.group(3) or m.group(4)) else
                               year_of(lambda y: dt.date(y, 1 if _half_of(m) == 1 else 7, 1), 6))),
        # Fiscal years: the model's fiscal year starts in January (semantic.CALENDAR), so FY2025 is calendar 2025
        (r"\b(?:fy\s*'?|fiscal\s+(?:year\s+)?)((?:19|20)?\d{2})\b",
         lambda m: _fiscal_year(m.group(1))),
        (r"\bq([1-4])\b", lambda m: _quarter_range(int(m.group(1)),
                                                year_of(lambda y: dt.date(y, 3 * int(m.group(1)) - 2, 1), 3))),
        (r"\b(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\s+((?:19|20)\d{2})\b",
         lambda m: _month_range(MONTHS[m.group(1)], int(m.group(2)))),
        (r"\b(?:since|from)\s+((?:19|20)\d{2})\b",
         lambda m: TimeRange(dt.date(int(m.group(1)), 1, 1).isoformat(), tomorrow.isoformat(),
                             f"Since {m.group(1)}")),
        (r"\b((?:19|20)\d{2})\b",
         lambda m: TimeRange(dt.date(int(m.group(1)), 1, 1).isoformat(), dt.date(int(m.group(1)) + 1, 1, 1).isoformat(),
                             m.group(1))),
        # A month named on its own ("what about January?"); not "may", which is usually a verb, nor abbreviations
        (r"\b(?:(?:in|for|during|about)\s+)?(january|february|march|april|june|july|august|september|october|"
         r"november|december)\b",
         lambda m: _month_range(MONTHS[m.group(1)], year_of(lambda y: dt.date(y, MONTHS[m.group(1)], 1), 1))),
        (r"\b(?:in|for|during)\s+(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\b",
         lambda m: _month_range(MONTHS[m.group(1)], year_of(lambda y: dt.date(y, MONTHS[m.group(1)], 1), 1))),
    ]
    for pattern, build in patterns:
        m = re.search(pattern, t)
        if m:
            return build(m), m.group(0)
    return None, None


def _half_of(m) -> int:
    word = (m.group(1) or m.group(5) or m.group(2) or "").lower()
    return 1 if word in ("1", "first", "1st") else 2


def _half_range(half: int, year: int) -> TimeRange:
    start = dt.date(year, 1 if half == 1 else 7, 1)
    return TimeRange(start.isoformat(), _add_months(start, 6).isoformat(), f"H{half} {year}")


def _fiscal_year(text: str) -> TimeRange:
    year = int(text) if len(text) == 4 else 2000 + int(text)
    return TimeRange(dt.date(year, 1, 1).isoformat(), dt.date(year + 1, 1, 1).isoformat(), f"FY{year}")


def _week_of(day: TimeRange) -> TimeRange:
    d = dt.date.fromisoformat(day.start)
    monday = d - dt.timedelta(days=d.weekday())
    return TimeRange(monday.isoformat(), (monday + dt.timedelta(days=7)).isoformat(), f"Week of {monday.day} {monday:%b %Y}")


def _quarter_range(q: int, year: int) -> TimeRange:
    start = dt.date(year, 3 * (q - 1) + 1, 1)
    return TimeRange(start.isoformat(), _add_months(start, 3).isoformat(), f"Q{q} {year}")


def _month_range(month: int, year: int) -> TimeRange:
    start = dt.date(year, month, 1)
    return TimeRange(start.isoformat(), _add_months(start, 1).isoformat(), f"{calendar.month_name[month]} {year}")


def _ahead(today: dt.date, n: int, unit: str) -> dt.date:
    if unit.startswith("month"):
        first = _add_months(today, n)
        return first.replace(day=min(today.day, calendar.monthrange(first.year, first.month)[1]))
    return today + dt.timedelta(days=n * (7 if unit.startswith("week") else 1))


def _day_range(day: int, month: int, year: str | None, year_of) -> TimeRange:
    y = int(year) if year else year_of(lambda y: dt.date(y, month, 1), 1)
    last = calendar.monthrange(y, month)[1]
    if not 1 <= day <= last:
        leap = " (it isn't a leap year)" if month == 2 and day == 29 else ""
        raise BadPeriod(f"{day} {calendar.month_name[month]} {y} isn't a date{leap}, so I haven't answered. "
                        f"{calendar.month_name[month]} {y} has {last} days.")
    start = dt.date(y, month, day)
    return TimeRange(start.isoformat(), (start + dt.timedelta(days=1)).isoformat(), f"{start.day} {start:%B %Y}")


def _year_in_data(start_of, months: int, today: dt.date, coverage: tuple | None) -> int:
    """The year of a month/quarter named without one: the latest that has started, unless that one has no data and
    another nearby year's does."""
    latest = today.year if start_of(today.year) <= today else today.year - 1
    if not coverage or not coverage[0] or not coverage[1]:
        return latest
    lo, hi = (dt.date.fromisoformat(str(c)[:10]) for c in coverage)
    in_data = lambda y: start_of(y) <= hi and _add_months(start_of(y), months) > lo
    if in_data(latest):
        return latest
    # Nearby years first, then the data's own years, newest first (a dataset that ended years ago)
    return next((y for y in (latest + 1, latest - 1, latest + 2, *range(hi.year, lo.year - 1, -1)) if in_data(y)),
                latest)


def _latest_year_for_quarter(q: int, today: dt.date) -> int:
    return today.year if dt.date(today.year, 3 * (q - 1) + 1, 1) <= today else today.year - 1


def _latest_year_for_month(month: int, today: dt.date) -> int:
    return today.year if month <= today.month else today.year - 1


def default_trend_range(grain: str, today: dt.date, coverage: tuple | None = None) -> TimeRange:
    if data_anchor(today, coverage) != today:
        usual = default_trend_range(grain, today)
        if usual.start > str(coverage[1])[:10]:  # the data stopped before the usual window starts
            latest = default_trend_range(grain, data_anchor(today, coverage) - dt.timedelta(days=1))
            return TimeRange(latest.start, latest.end, f"{_months_label(latest)}, the latest in the data")
    tomorrow = (today + dt.timedelta(days=1)).isoformat()
    if coverage and coverage[1] and str(coverage[1])[:10] > today.isoformat():
        # Planned data (leave, bookings) runs past today: a trend shows it all, not just the past.
        lo, hi = (dt.date.fromisoformat(str(c)[:10]) for c in coverage)
        return TimeRange(lo.isoformat(), (hi + dt.timedelta(days=1)).isoformat(),
                         f"{lo:%B %Y} to {hi:%B %Y}, all the data")
    if grain == "day":
        return TimeRange((today - dt.timedelta(days=29)).isoformat(), tomorrow, "Last 30 days")
    if grain == "week":
        return TimeRange((today - dt.timedelta(days=today.weekday() + 7 * 11)).isoformat(), tomorrow, "Last 12 weeks")
    if grain == "quarter":
        return TimeRange(_add_months(_quarter_start(today), -21).isoformat(), tomorrow, "Last 8 quarters")
    if grain == "year":
        return TimeRange("1900-01-01", tomorrow, "All time")
    return TimeRange(_add_months(_month_start(today), -11).isoformat(), tomorrow, "Last 12 months")


# ---- two periods in one question: "August vs September 2026", "from Q2 to Q3", "between 1 Aug and 30 Sep 2026" ----
_DAY = r"\d{1,2}(?:st|nd|rd|th)?(?!\d)"
_MON = "(?:" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\b"
_YR = r"(?:19|20)\d{2}"
_PT = (rf"(?:{_DAY}\s+(?:of\s+)?{_MON}(?:\s+{_YR})?|{_MON}\s+{_DAY}(?:,?\s+{_YR})?|{_MON}(?:\s+{_YR})?"
       rf"|q[1-4](?:\s+{_YR})?|h[12](?:\s+{_YR})?|{_YR}|{_DAY})")
_JOIN = r"(to|until|till|through|thru|-|–|and|vs\.?|versus|v|compared\s+(?:to|with)|against)"
TWO_PERIODS = re.compile(rf"(?:\b(from|between)\s+)?\b({_PT})\s*{_JOIN}\s*(?:the\s+)?({_PT})(?![\w-])")
CHANGE_WORDS = re.compile(r"\b(change|changed|changes|compare|compared|comparison|difference|differ|grow|grew|growth|"
                          r"drop|dropped|fall|fell|rise|rose|increase|increased|decrease|decreased|move|moved|went|go|"
                          r"gone|shift|shifted|why|what drove|what happened)\b")
COMPARE_JOINS = ("vs", "vs.", "versus", "v", "against")


def _year_of_token(token: str) -> str | None:
    m = re.search(_YR, token)
    return m.group(0) if m else None


def two_periods(text: str, today: dt.date, coverage: tuple | None = None) -> dict | None:
    """Two periods joined in one phrase. Returns {"span", "kind": "range"|"compare"|"bad", ...} or None.

    A range ("from August to October 2026", "between 1 Aug and 30 Sep") covers both ends. A comparison ("August vs
    September", "how did it change from Q2 to Q3") reads the later period against the earlier one, which must be the
    period just before it or the same period a year earlier: those are the comparisons the semantic layer runs."""
    for m in TWO_PERIODS.finditer(text):
        lead, first, joiner, second = m.group(1), m.group(2).strip(), m.group(3).strip(), m.group(4).strip()
        if re.fullmatch(_DAY, second) or (re.fullmatch(_DAY, first) and re.fullmatch(_YR, second)):
            continue  # "5 to 10", "3 and 2026": numbers, not periods
        if joiner == "and" and not lead and re.fullmatch(_DAY, first):
            continue
        try:
            b, _ = _parse_time(second, today, coverage)
            if b is None:
                continue
            a_text = first
            borrowed = False
            if re.fullmatch(_DAY, first):  # "21 and 25 December 2026": the first day takes the second's month and year
                d2 = dt.date.fromisoformat(b.start)
                day_num = re.match(r"\d+", first).group(0)
                a_text = f"{day_num} {calendar.month_name[d2.month].lower()} {d2.year}"
                borrowed = True
            elif not _year_of_token(first) and _year_of_token(second) and not re.fullmatch(_YR, second):
                a_text = f"{first} {_year_of_token(second)}"
                borrowed = True
            a, _ = _parse_time(a_text, today, coverage)
            if a is None:
                continue
            if borrowed and a.start > b.start and not re.fullmatch(_DAY, first):  # "December to February 2027"
                y = int(_year_of_token(a_text)) - 1
                a, _ = _parse_time(a_text.replace(str(y + 1), str(y)), today, coverage)
        except BadPeriod as exc:
            return {"span": m.group(0), "kind": "bad", "prompt": str(exc)}
        compare = joiner in COMPARE_JOINS or joiner.startswith("compared") or (
            joiner == "and" and not lead) or bool(CHANGE_WORDS.search(text))
        if not compare:
            start, end = min(a.start, b.start), max(a.end, b.end)
            if start >= end or a.start > b.start:
                return {"span": m.group(0), "kind": "bad",
                        "prompt": f"“{m.group(0).strip()}” runs backwards, so I haven't answered. Name the earlier "
                                  "date first."}
            label = _months_label(TimeRange(start, end, ""))
            return {"span": m.group(0), "kind": "range", "range": TimeRange(start, end, label)}
        cur, prev = (b, a) if b.start >= a.start else (a, b)
        for kind in ("previous_period", "previous_year"):
            shifted = shift_range(cur, kind)
            if (shifted.start, shifted.end) == (prev.start, prev.end):
                return {"span": m.group(0), "kind": "compare", "range": cur, "compare": kind}
        return {"span": m.group(0), "kind": "bad",
                "prompt": f"I can compare a period with the one just before it, or with the same period a year "
                          f"earlier. {prev.label} and {cur.label} are neither, so I haven't answered. Ask about each "
                          f"period on its own, or for a monthly trend that covers both."}
    return None


# ---- periods named relative to the one on screen: "the month before", "same month last year" ----
REL_BEFORE = re.compile(r"\b(?:the\s+)?(?:month|quarter|year|week|period|day|one)\s+(?:before|earlier)\b"
                        r"|\b(?:the\s+)?(?:previous|prior|preceding)\s+(?:one|period)\b")
REL_AFTER = re.compile(r"\b(?:the\s+)?(?:month|quarter|year|week|period|day|one)\s+(?:after|later)\b"
                       r"|\b(?:the\s+)?following\s+(?:month|quarter|year|week|period|day|one)\b")
REL_NEXT = re.compile(r"\b(?:the\s+)?next\s+(?:month|quarter|year|week|period|day|one)\b")
REL_YEAR_EARLIER = re.compile(r"\b(?:the\s+)?same\s+(?:month|quarter|week|day|period|time)\s+(?:of\s+|in\s+)?"
                              r"(?:last\s+year|a\s+year\s+(?:earlier|before|ago)|the\s+year\s+before)\b"
                              r"|\ba\s+year\s+(?:earlier|before)\b")


def _forward(tr: TimeRange) -> TimeRange:
    """The period of the same length right after `tr` (calendar-aligned for whole months)."""
    start, end = dt.date.fromisoformat(tr.start), dt.date.fromisoformat(tr.end)
    if start.day == 1 and end.day == 1:
        months = (end.year - start.year) * 12 + end.month - start.month
        new = TimeRange(end.isoformat(), _add_months(end, months).isoformat(), "")
    else:
        new = TimeRange(end.isoformat(), (end + (end - start)).isoformat(), "")
    return TimeRange(new.start, new.end, _period_label(new))


def _period_label(tr: TimeRange) -> str:
    start, end = dt.date.fromisoformat(tr.start), dt.date.fromisoformat(tr.end)
    if start.day == 1 and end.day == 1:
        months = (end.year - start.year) * 12 + end.month - start.month
        if months == 3 and start.month % 3 == 1:
            return f"Q{(start.month - 1) // 3 + 1} {start.year}"
        if months == 12 and start.month == 1:
            return str(start.year)
        if months == 6 and start.month in (1, 7):
            return f"H{1 if start.month == 1 else 2} {start.year}"
    if (end - start).days == 1:
        return f"{start.day} {start:%B %Y}"
    return _months_label(tr)


def relative_period(text: str, shown: TimeRange, today: dt.date) -> tuple | None:
    """("the month before" -> the period before the one on screen). Returns (TimeRange, span, note) or None."""
    for rx, move in ((REL_YEAR_EARLIER, "previous_year"), (REL_BEFORE, "previous_period"), (REL_AFTER, "next"),
                     (REL_NEXT, "next")):
        m = rx.search(text)
        if not m:
            continue
        if rx is REL_NEXT and shown.end > _month_start(today).isoformat():
            return None  # the period on screen is current: "next month" means next month from today
        if move == "next":
            tr = _forward(shown)
        else:
            tr = shift_range(shown, move)
            tr = TimeRange(tr.start, tr.end, _period_label(tr))
        named = _period_label(shown)
        return tr, m.group(0), (f"Read “{m.group(0).strip()}” as {tr.label}, the period "
                                f"{'after' if move == 'next' else 'before' if move == 'previous_period' else 'a year before'}"
                                f" {named} in your previous question.")
    return None


GRAIN_PATTERNS = [
    (r"\b(?:daily|by day|per day|each day|day by day|day over day)\b", "day"),
    (r"\b(?:weekly|by week|per week|each week|week over week|wow)\b", "week"),
    (r"\b(?:monthly|by month|per month|each month|month over month|mom|month by month)\b", "month"),
    (r"\b(?:quarterly|by quarter|per quarter|each quarter|quarter over quarter|qoq)\b", "quarter"),
    (r"\b(?:yearly|annually|annual|by year|per year|each year)\b", "year"),
    (r"\b(?:trend|trends|trending|over time|time series|timeline|history|historical)\b", "auto"),
]
COMPARE_PATTERNS = [
    (r"\b(?:vs\.?|versus|compared? (?:to|with)|against)\s+(?:the\s+)?(?:same\s+period\s+)?last\s+year\b", "previous_year"),
    (r"\b(?:vs\.?|versus|compared? (?:to|with)|against)\s+(?:the\s+)?same\s+(?:month|quarter|week|day|period|time)"
     r"\s+(?:of\s+|in\s+)?(?:last\s+year|a\s+year\s+(?:earlier|before|ago)|the\s+year\s+before)\b", "previous_year"),
    (r"\b(?:vs\.?|versus|compared? (?:to|with)|against)\s+(?:the\s+)?(?:month|quarter|week|day|period|year)\s+before\b",
     "previous_period"),
    (r"\b(?:yoy|year over year|year-over-year|same period last year)\b", "previous_year"),
    (r"\b(?:vs\.?|versus|compared? (?:to|with)|against)\s+(?:the\s+)?(?:previous|prior|last)\s+(?:period|month|quarter|week)\b",
     "previous_period"),
    (r"\b(?:change|changed|compare|compared|comparison|up or down|delta)\b", "previous_period"),
]


def _phrase_regex(phrase: str) -> str:
    return r"(?<![\w-])" + re.escape(phrase) + r"(?![\w-])"


# Words right before a breakdown noun that make it a grouping ("top 5 customers", "by customer", "among clients").
GROUPING_BEFORE = r"\b(?:top|bottom|by|per|each|every|which|among(?:st)?|for|of|from)\s+(?:\d+\s+)?(?:the\s+|all\s+|our\s+)?$"
LIST_JOIN = r"\s*(?:,|&|and|,\s*and)\s*"


class RuleParser:
    def __init__(self, model: SemanticModel, dimension_values: dict):
        """`dimension_values` maps dimension name -> list of distinct values (for filter detection)."""
        self.model = model
        self.coverage = None  # (first, last) date in the data; the engine sets it
        terms = lambda items: sorted(
            ((normalize(s).strip(), name) for name, syns in items for s in syns), key=lambda x: -len(x[0]))
        self.metric_terms = terms((m["name"], m.get("synonyms", []) + [m["label"]]) for m in model.metrics.values())
        self.dimension_terms = terms((d["name"], d.get("synonyms", []) + [d["label"]])
                                     for d in model.dimensions.values())
        self.ambiguous_terms = sorted(((normalize(t).strip(), opts) for t, opts in model.ambiguous_terms.items()),
                                      key=lambda x: -len(x[0]))
        by_term: dict = {}
        for dim, values in dimension_values.items():
            for v in values:
                base = normalize(v).strip()
                if len(base) < 2:
                    continue
                for form in {base, base + "s", base + "es"}:
                    by_term.setdefault(form, [])
                    if (dim, v) not in by_term[form]:
                        by_term[form].append((dim, v))
        # A value spelled like a dimension word ("Consultant" grade vs "consultants") is read as the dimension.
        dim_words = {t for t, _ in self.dimension_terms} | {t for t, _ in self.metric_terms}
        neg = r"(?:\b(" + "|".join(NEGATIONS) + r")\s+(?:the\s+)?)?"
        self.value_terms = [(t, c, re.compile(neg + _phrase_regex(t)))
                            for t, c in sorted(by_term.items(), key=lambda x: -len(x[0])) if t not in dim_words]
        self.metric_terms = [(t, n, re.compile(_phrase_regex(t))) for t, n in self.metric_terms]
        self.dimension_terms = [(t, n, re.compile(
            r"(?:\b(?:by|per|across|each|every|split by|broken down by|breakdown by|for each)\s+)?" + _phrase_regex(t)))
            for t, n in self.dimension_terms]
        self.ambiguous_terms = [(t, o, re.compile(_phrase_regex(t))) for t, o in self.ambiguous_terms]
        # Words the model can measure or group by: a concept it lacks ("budget") is named, not swapped for another.
        self.vocab = set()
        for item in list(model.metrics.values()) + list(model.dimensions.values()):
            for text in [item["name"].replace("_", " "), item.get("label", ""), *item.get("synonyms", [])]:
                self.vocab.update(normalize(text).split())
        # One word of a longer value ("Juniper" in "Juniper Pharma"): offered as a choice, never applied silently.
        self.word_index: dict = {}
        for dim, values in dimension_values.items():
            for v in values:
                words = normalize(v).split()
                if len(words) < 2:
                    continue
                for w in set(words):
                    if len(w) >= 3 and w not in STOPWORDS and w not in dim_words and not w.isdigit():
                        self.word_index.setdefault(w, [])
                        if (dim, v) not in self.word_index[w]:
                            self.word_index[w].append((dim, v))

    def parse(self, question: str, context: SemanticQuery | None = None,
              today: dt.date | None = None, clarifications: dict | None = None) -> Interpretation:
        today = today or dt.date.today()
        clar = clarifications or {}
        raw = question.strip()
        lowered = raw.lower()
        text = normalize(raw)
        notes, ambiguities = [], []
        score = 0.0

        def consume(span: str):
            nonlocal text
            text = text.replace(span, " ", 1)

        # Concepts this model has no data for: said plainly, before anything else is read.
        for words, what in ABSENT_CONCEPTS:
            hit = re.search(words, text)
            if hit and not (set(hit.group(0).split()) & self.vocab):
                ambiguities.append({"kind": "message", "term": None,
                                    "prompt": what.format(label=self.model.label,
                                                          example=self.model.metrics[self.model.featured_metrics[0]]
                                                          ["label"].lower())})
                break

        # "for all statuses" widens a default filter (approved leave only); it doesn't ask for a breakdown by status.
        for m_all in re.finditer(r"\b(?:for\s+|across\s+|of\s+)?(?:all|any|every)\s+(?:statuses|status|states)\b"
                                 r"|\bregardless\s+of\s+(?:the\s+)?status\b|\bwhatever\s+(?:the\s+)?status\b", text):
            text = text.replace(m_all.group(0), " ", 1)

        # 0. "why / what drove" questions ask for driver analysis
        # Ignore "why" words that are part of a breakdown's name ("return reason", "reason for return").
        probe = text
        for _, _, rx in self.dimension_terms:
            probe = rx.sub(" ", probe)
        why = EXPLAIN_PATTERN.search(probe)
        explain = bool(why)
        claimed = "down" if DOWN_WORDS.search(text) else ("up" if UP_WORDS.search(text) else None)
        if explain:
            consume(why.group(0))
            score += 0.5

        # 1a. two periods in one phrase: a range ("from August to October") or a comparison ("August vs September")
        compare, time_range, span, paired = None, None, None, False
        pair = two_periods(text, today, self.coverage)
        if pair:
            consume(pair["span"])
            paired = True
            if pair["kind"] == "bad":
                ambiguities.append({"kind": "message", "term": None, "prompt": pair["prompt"]})
            else:
                time_range = pair["range"]
                compare = pair.get("compare")
                score += 1.5

        # 1. comparison ("vs last year") before time, so "last year" isn't read as the range.
        for pattern, kind in COMPARE_PATTERNS:
            m = re.search(pattern, text)
            if m:
                compare = compare or kind
                consume(m.group(0))
                score += 0.5
                break

        # 1b. a period named relative to the one on screen ("the month before", "same month last year")
        shown_range = context.time_range if context is not None else None
        rel = relative_period(text, shown_range, today) if (shown_range and not paired) else None
        if rel:
            time_range, rel_span, rel_note = rel
            consume(rel_span)
            notes.append(rel_note)
            score += 1
            paired = True

        # 2. time range
        if not paired:
            try:
                time_range, span = parse_time(text, today, self.coverage)
            except BadPeriod as exc:
                time_range, span = None, None
                ambiguities.append({"kind": "message", "term": None, "prompt": str(exc)})
        # "The last few months" after a question about 2019 means the end of 2019: it refers to what is on screen.
        shown = context.time_range if context is not None else None
        if span and VAGUE_COUNT.search(span) and shown and shown.end < today.isoformat():
            time_range, span = parse_time(text, dt.date.fromisoformat(shown.end), self.coverage)
            time_range = TimeRange(time_range.start, time_range.end, _months_label(time_range))
            notes.append(f"Read “{span.strip()}” as {time_range.label}: counted back from the end of the period in "
                         "your previous question.")
        all_time = False
        if span:
            consume(span)
            score += 1
        elif ALL_TIME.search(text):  # explicitly no period: also stops the conversation's period carrying over
            consume(ALL_TIME.search(text).group(0))
            all_time = True
            score += 0.5
        elif VAGUE_TIME.search(text):
            consume(VAGUE_TIME.search(text).group(0))
            if "time" not in clar:
                ambiguities.append({"kind": "time", "term": "recently"})
        if clar.get("time"):
            time_range = TimeRange(**clar["time"])
        if clar.get("compare"):
            compare = clar["compare"]

        # 3. time grain
        grain = None
        for pattern, g in GRAIN_PATTERNS:  # consume every time word: "monthly sales trend" uses "monthly" and "trend"
            m = re.search(pattern, text)
            if m and self._inside_value(text, m):  # "annual leave" is a leave type, not a yearly breakdown
                continue
            if m:
                if grain is None:  # explicit grains come before "trend" in the list, so they win
                    grain = g
                    score += 1
                consume(m.group(0))

        # 4. top / bottom N
        limit, order_dir, wants_rank = None, "desc", False
        m = re.search(r"\b(top|bottom|best|worst|highest|lowest|largest|smallest|biggest)\s+(\d+|"
                      + "|".join(NUMBER_WORDS) + r")\b", text)
        rank_hint = ""
        if m:
            limit = _num(m.group(2))
            order_dir = "asc" if m.group(1) in ("bottom", "worst", "lowest", "smallest") else "desc"
            rank_hint = text[m.end():].lstrip()  # "top 5 clients by ..." ranks clients
            consume(m.group(0))
            score += 0.5
        elif re.search(r"\b(lowest|least|worst|bottom|smallest|weakest|fewest|underperform\w*)\b", text):
            order_dir, wants_rank = "asc", True
        elif re.search(r"\b(highest|most|best|top|largest|biggest|strongest|leading|leader)\b", text):
            wants_rank = True

        # 5. metrics (before values, so "how many consultants" is a metric)
        metrics, taken, asked_at = [], [], {}
        before = text  # longest terms match first; the answer should follow the order the question names them
        for term, name, rx in self.metric_terms:
            m = rx.search(text)
            v = m and self._value_overlapping(text, m)
            if m and metrics and v and v[0] <= m.start() and m.end() <= v[1]:
                continue  # "leave" inside "annual leave" once "leave bookings" was already read
            if m:
                spot = next((h for h in rx.finditer(before)
                             if not any(h.start() < b and a < h.end() for a, b in taken)), None)
                if spot:
                    taken.append(spot.span())
                if name not in metrics:
                    metrics.append(name)
                    asked_at[name] = spot.start() if spot else len(before)
                if v:  # "annual leave days": the leave-days measure, and the words "annual leave" stay for step 6
                    (a, b), (va, vb) = m.span(), v
                    text = (text[:a] + ("" if va < a else " ") + text[max(a, va):min(b, vb)]
                            + ("" if vb > b else " ") + text[b:])
                else:
                    consume(m.group(0))
                score += 1.5
        # 5b. A plural breakdown noun can mean "how many": "orders and customers by region" counts customers,
        # and so does "customers by region". "Top 5 customers", "sales by customer" and "among customers" don't.
        for name, metric in self.model.metrics.items():
            dim = metric.get("counts")
            if not dim or name in metrics or clar.get("metric"):
                continue
            for _, d, rx in self.dimension_terms:
                hit = d == dim and next((h for h in rx.finditer(before)
                                         if not any(h.start() < b and a < h.end() for a, b in taken)), None)
                if not hit or re.search(GROUPING_BEFORE, before[:hit.start()]):
                    continue
                listed = any(re.fullmatch(LIST_JOIN, before[b:hit.start()]) or re.fullmatch(LIST_JOIN, before[hit.end():a])
                             for a, b in taken)
                split = not metrics and any(rx2.match(re.sub(r"^\s*(?:by|per|across)\s+", "", before[hit.end():]))
                                            and re.match(r"\s*(?:by|per|across)\s", before[hit.end():])
                                            for _, d2, rx2 in self.dimension_terms if d2 != dim)
                if listed or split:
                    metrics.append(name)
                    asked_at[name] = hit.start()
                    taken.append(hit.span())
                    consume(hit.group(0))
                    score += 1.5
                    break
        metrics.sort(key=lambda n: asked_at[n])
        if not metrics and re.search(r"\bhow many\b", lowered) and "headcount" in self.model.metrics:
            if re.search(r"\b(consultants|people|employees|staff)\b", lowered):
                metrics.append("headcount")
                score += 1
        if clar.get("metric"):
            metrics = [clar["metric"]]
        elif not metrics:
            for term, options, rx in self.ambiguous_terms:
                if rx.search(text):
                    consume(term)
                    ambiguities.append({"kind": "metric", "term": term, "options": options})
                    break

        # 6. filters from known dimension values ("India", "excluding Strategy")
        filters: dict = {}
        value_hits = []  # (the words matched, dimension) for single-meaning values: "directors" -> grade
        resolved = {r["term"]: r for r in clar.get("values", [])}
        used_resolved = set()
        for term, candidates, rx in self.value_terms:
            m = rx.search(text)
            if not m:
                continue
            if len(candidates) > 1 and term not in resolved:
                # "no backfill arranged": the breakdown named right after the value says which "No" it is
                after = text[m.end():].lstrip()
                named = next(((d, dm.group(0)) for _, d, drx in self.dimension_terms
                              for dm in [drx.match(after)] if dm and any(c[0] == d for c in candidates)), None)
                if named:
                    candidates = [c for c in candidates if c[0] == named[0]][:1]
                    text = text[:m.end()] + " " + after.replace(named[1], " ", 1)
            consume(m.group(0))
            score += 1
            if len(candidates) > 1:  # the same word is a value of several dimensions
                if term in resolved:
                    candidates = [(resolved[term]["dimension"], resolved[term]["value"])]
                    used_resolved.add(term)
                else:
                    ambiguities.append({"kind": "value", "term": term, "options": candidates})
                    continue
            dim, value = candidates[0]
            op = "not_in" if m.group(1) else "in"
            if op == "in":
                value_hits.append((m.group(0)[len(m.group(1) or ""):].strip(), dim))
            f = filters.setdefault((dim, op), Filter(dim, op, []))
            if value not in f.values:
                f.values.append(value)

        # 6a. A choice the user made for a partial name ("Juniper" -> Juniper Pharma)
        for term, r in resolved.items():
            if term in used_resolved or r.get("dimension") not in self.model.dimensions:
                continue
            hit = re.search(_phrase_regex(term), text)
            if hit:
                consume(hit.group(0))
            f = filters.setdefault((r["dimension"], "in"), Filter(r["dimension"], "in", []))
            if r["value"] not in f.values:
                f.values.append(r["value"])
            value_hits.append((term, r["dimension"]))
            score += 1

        # 6c. People within a group: "the 5 directors with the lowest utilization" ranks consultants who are
        # directors; "which of them had the lowest" ranks the people (or groups) the previous answer was about.
        people = None
        if re.search(RANK_LOW + "|" + RANK_HIGH, before):
            direction = "asc" if re.search(RANK_LOW, before) else "desc"
            for words, dim in value_hits:
                n = re.search(rf"\b(\d+|{'|'.join(NUMBER_WORDS)})\s+{re.escape(words)}\b", before)
                entity = self._entity_of(dim)
                if n and entity and not limit:
                    limit, order_dir, people = _num(n.group(1)), direction, entity
                    text = re.sub(rf"\b{re.escape(n.group(1))}\b", " ", text, count=1)
                    score += 0.5
                    break
            them = re.search(r"\b(?:which|who)\s+(?:of\s+(?:them|those|these)|ones)\b|\bwho\b", text)
            if not people and them:
                people, order_dir, wants_rank = "them", direction, True
                consume(them.group(0))
        # "Who is on leave in January?" lists the people: grouped by the thing that is counted (names, not IDs).
        who = not people and bool(re.search(r"^\W*who\b|\bwho\s+(?:is|are|was|were|will|has|have|had|took|takes)\b",
                                            text))

        # 6b. "among consultants in India": "among" introduces who is counted. Its noun becomes a breakdown only
        # when nothing else is ("revenue among regions" still means by region).
        population = set()
        for am in list(re.finditer(r"\bamong(?:st)?\s+(?:the\s+|all\s+|our\s+)?", text))[::-1]:
            after = text[am.end():]
            for _, name, rx in self.dimension_terms:
                if rx.match(after):
                    population.add(name)
                    break
            text = text[:am.start()] + " " + after

        # 7. group-by dimensions
        dims = []
        for term, name, rx in self.dimension_terms:
            m = rx.search(text)
            if m:
                if name not in dims:
                    dims.append(name)
                consume(m.group(0))
                score += 1
        if population and set(dims) - population:
            dims = [d for d in dims if d not in population]
        if people and people != "them" and people not in dims:
            dims.insert(0, people)
        if clar.get("dimension"):
            dims = [clar["dimension"]]

        # 8. assemble, with follow-up merging
        refers_back = bool(re.search(r"\b(?:that|it|this|those|these|them|instead|as well|too)\b", lowered))
        is_follow_up = context is not None and bool(context.metrics) and (
            lowered.startswith(FOLLOW_UP_CUES) or people == "them" or bool(rel)
            or bool(re.search(r"\binstead\b", lowered))
            or (not metrics and (score > 0 or compare) and (len(lowered.split()) <= 6 or refers_back))
        ) and not any(a["kind"] == "metric" for a in ambiguities)
        if is_follow_up:
            q = copy.deepcopy(context)
            q.explain = explain
            notes.append("Building on your previous question.")
            if metrics:
                q.metrics = metrics
            if dims:
                q.dimensions = dims
            if re.search(r"\b(total|overall|in total|all up)\b", lowered) and not dims:
                q.dimensions = []
            if time_range:
                q.time_range = time_range
            elif all_time:
                q.time_range = None
            if grain:
                q.time_grain = None if grain == "auto" and q.time_grain else (grain if grain != "auto" else "month")
            if compare:
                q.compare = compare
            for f in filters.values():
                # A new value for the same dimension replaces the old filter ("what about India?")
                q.filters = [x for x in q.filters if x.dimension != f.dimension] + [f]
            if limit:
                q.limit, q.order_dir = limit, order_dir
            if people == "them" and not dims:
                # "Which of them": the groups already shown, or else the people inside the filtered group
                q.dimensions = q.dimensions or [e for e in (self._entity_of(f.dimension) for f in q.filters) if e][:1]
        else:
            if (people == "them" or who) and not dims:  # "who had the lowest ..." with nothing to refer back to
                entities = self._entities()
                dims = entities[:1] if len(entities) == 1 else dims
            q = SemanticQuery(
                metrics=metrics,
                dimensions=dims,
                filters=list(filters.values()),
                time_range=time_range,
                time_grain=((self.model.time or {}).get("default_grain", "month") if grain == "auto" else grain),
                compare=compare,
                order_dir=order_dir,
                limit=limit,
                explain=explain,
            )
            if not metrics and not any(a["kind"] == "metric" for a in ambiguities):
                ambiguities.append({"kind": "metric", "term": None, "options": list(self.model.featured_metrics)})
            carried = context.time_range if context is not None else None
            latest = self._latest_closed_month(today)
            status_word = re.search(r"\b(?:doing|performing|going|looking|tracking|at the moment|right now|currently)\b",
                                    lowered)
            if (not carried and not time_range and not all_time and not grain and not explain and latest and metrics
                    and "time" not in clar and not dims
                    and (status_word or (self._current_data(today)
                                         and any(not self.model.metrics[m].get("additive") for m in metrics)))):
                # A rate with no period ("how is utilization doing?"): the latest full month, said out loud, rather
                # than an average over every month in the data.
                q.time_range = latest
                if status_word and not compare and not dims:
                    q.compare = "previous_period"
                notes.append(f"No period given, so I used the latest full month, {latest.label}"
                             + (", against the month before" if q.compare else "")
                             + ". Say “all time” for every period.")
            if carried and not time_range and not all_time and not grain and "time" not in clar:
                # Mid-conversation, a question that names no period means the one being discussed. Said out loud,
                # with how to widen it, rather than silently switching to all data.
                q.time_range = copy.deepcopy(carried)
                when = (carried.label or f"{carried.start} to {carried.end}")
                notes.append(f"Same period as your previous question: {when}. "
                             "Say \u201call time\u201d to use all the data.")

        if q.explain:
            # "Why" compares two periods; the time question is asked rather than guessed.
            if not q.time_range and "time" not in clar and not any(a["kind"] == "time" for a in ambiguities):
                ambiguities.append({"kind": "explain_period", "term": None})
            q.compare = q.compare or "previous_period"
            q.dimensions, q.time_grain, q.limit = [], None, None
        else:
            if q.compare and not q.time_range:
                q.time_range = TimeRange(dt.date(today.year, 1, 1).isoformat(),
                                         (today + dt.timedelta(days=1)).isoformat(), "Year to date")
                notes.append("No period given for the comparison, so I used year to date.")
            if q.time_grain and not q.time_range:
                q.time_range = default_trend_range(q.time_grain, today, self.coverage)
                notes.append(f"No period given for the trend, so I used {q.time_range.label.lower()}.")
            if limit and not q.dimensions and not q.time_grain:
                ambiguities.append({"kind": "dimension", "term": None})
            if q.limit and q.dimensions:
                q.order_by = q.metrics[0] if q.metrics else None
            ranked = next((name for _, name, rx in self.dimension_terms if rank_hint and rx.match(rank_hint)), None)
            if q.limit and ranked in q.dimensions and len(q.dimensions) > 1 and not q.time_grain:
                q.rank_dimension = ranked
                q.dimensions = [ranked] + [d for d in q.dimensions if d != ranked]
            if wants_rank and q.dimensions and not q.time_grain and q.metrics:
                q.order_by, q.order_dir = q.metrics[0], order_dir

        matched = {"metrics": metrics, "dimensions": dims, "filters": [f.__dict__ for f in filters.values()],
                   "time": time_range.label if time_range else None, "grain": grain, "compare": compare,
                   "explain": explain}
        # Short words with a digit ("h1", "q5", "fy") are kept: a period the rules didn't read must be asked about.
        leftovers = [w for w in text.split() if w not in STOPWORDS and (len(w) > 2 or any(c.isdigit() for c in w))]
        partial = next((w for w in leftovers if w in self.word_index), None)
        if partial and not ambiguities:
            options = self.word_index[partial]
            if len(options) <= 12:
                ambiguities.append({"kind": "value", "term": partial, "options": options})
            else:
                dims_named = sorted({self.model.dimensions[d]["label"].lower() for d, _ in options})
                ambiguities.append({"kind": "message", "term": None,
                                    "prompt": f"“{partial}” is part of {len(options)} names ({', '.join(dims_named)}). "
                                              "Give the full name so I can answer for the right one."})
        if leftovers and (metrics or dims or filters) and not ambiguities:
            ambiguities.append({"kind": "constraint", "term": " ".join(leftovers)[:120]})
        confidence = min(1.0, score / 3.0) * (0.6 if len(leftovers) > 3 else 1.0)
        if (not metrics and not dims and not filters and not time_range and not is_follow_up and not explain
                and not any(a["kind"] == "metric" and a["term"] for a in ambiguities)):
            confidence = 0.0
        return Interpretation(q, confidence, notes, is_follow_up, matched, ambiguities, claimed, leftovers)

    def _current_data(self, today: dt.date) -> bool:
        """Data that is still being added to (its last date within about six weeks of today)."""
        return bool(self.coverage and self.coverage[1]
                    and (today - dt.date.fromisoformat(str(self.coverage[1])[:10])).days <= 45)

    def _latest_closed_month(self, today: dt.date) -> TimeRange | None:
        """The last complete month with data, or None for planning data that runs past today (leave, bookings)."""
        if not self.model.time or not self.coverage or not self.coverage[0] or not self.coverage[1]:
            return None
        if str(self.coverage[1])[:10] > today.isoformat():
            return None
        end = _month_start(data_anchor(today, self.coverage))
        start = _add_months(end, -1)
        if start.isoformat() < str(self.coverage[0])[:10]:
            return None
        return TimeRange(start.isoformat(), end.isoformat(), f"{start:%B %Y}")

    def _value_overlapping(self, text: str, m) -> tuple | None:
        """The span of a value name of several words that shares words with this match without being it."""
        for t, _, rx in self.value_terms:
            if " " not in t:
                continue
            for h in rx.finditer(text):
                if h.start() < m.end() and m.start() < h.end() and h.span() != m.span():
                    return h.span()
        return None

    def _inside_value(self, text: str, m) -> bool:
        """Is this match part of a longer value name in the question ("annual" in "Annual leave")?"""
        word = m.group(0)
        return any(word in t and len(t) > len(word) and any(h.start() <= m.start() and m.end() <= h.end()
                                                           for h in rx.finditer(text))
                   for t, _, rx in self.value_terms)

    def _entities(self) -> list:
        """Breakdowns that are things you count, such as consultants or customers."""
        return list(dict.fromkeys(m["counts"] for m in self.model.metrics.values() if m.get("counts")))

    def _entity_of(self, dim: str) -> str | None:
        """The counted thing a value describes: a grade (Director) describes consultants. Same table, so same rows."""
        if dim not in self.model.dimensions:
            return None
        join = self.model.dimensions[dim].get("join")
        return next((e for e in self._entities() if e != dim and self.model.dimensions[e].get("join") == join), None)


STOPWORDS = set("""
what whats was were is are the show me give tell how much many did does do our we for of in on at to and
with total overall all please can you could would list find get see which who where when there their this
that those these a an by per vs between from into over across each every it its be been being has have had
any some value values number numbers figure figures report data look like doing perform performance breakdown
split broken down level amount sum versus about latest current recent so far rank ranked ranking compare
growth grow grew change changed increase decrease delta highest lowest most least best worst top bottom had now just only
drop dropped fall fell decline declined up rise rose happen happened why driving drove caused
same but instead also then again too
booked book planned scheduled taken lose lost losing approval including incl included plus
""".split())
