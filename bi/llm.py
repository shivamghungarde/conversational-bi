"""Optional on-premises LLM interpreter for phrasings the rule parser can't handle.

Questions must not leave the network, so this only talks to a self-hosted,
OpenAI-compatible chat endpoint (Ollama, vLLM, LM Studio, llama.cpp server)
and refuses any endpoint that doesn't resolve to a loopback or private address.

The model sees bounded dimension value candidates (which may contain business names), but never raw fact
rows. Normally it fills in a JSON SemanticQuery whose metric/dimension names are constrained by JSON-schema
enums, and the result goes through the same validator as everything else.

Fallback: when the semantic model can't express a question, it may draft one SELECT from table and column
names. That SQL is untrusted, checked by bi/sqlguard.py, run read-only, and labelled unverified.

Off unless configured:
  BI_LOCAL_LLM_URL     e.g. http://localhost:11434   (Ollama) or http://10.0.0.5:8000 (vLLM)
  BI_LOCAL_LLM_MODEL   e.g. llama3.1:8b-instruct
  BI_SQL_FALLBACK      1 (default): when neither the rules nor the model's governed reading can answer, the model
                       drafts one guarded SELECT and the answer is marked Unverified. 0 turns drafting off
"""
from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import json
import os
import re
import socket
import urllib.request
import http.client
from urllib.parse import urlparse

from .parser import ALL_TIME, MONTHS, parse_time

# Words that put a question in time. Without one, a period in the model's reading was invented.
TIME_WORDS = re.compile(r"\b(?:" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r"|(?:19|20)\d{2}|q[1-4]|"
                        r"day|days|today|yesterday|tomorrow|tonight|week|weeks|weekend|month|months|quarter|quarters|"
                        r"year|years|ytd|mtd|qtd|since|until|till|before|after|between|ago|during|recent|recently|"
                        r"lately|christmas|xmas|easter|diwali|holidays?|season|summer|winter|spring|autumn|fall|"
                        r"\d{1,2}[/-]\d{1,2})\b")
from .semantic import GRAINS, SemanticModel, SemanticQuery

# Local models can take a few seconds per reading; set BI_LOCAL_LLM_TIMEOUT for slower hardware.
TIMEOUT_SECONDS = float(os.environ.get("BI_LOCAL_LLM_TIMEOUT", "30"))


def _addresses(url):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        return []
    try:
        addrs = {ipaddress.ip_address(i[4][0].split("%")[0]) for i in socket.getaddrinfo(parsed.hostname, parsed.port or 80)}
    except (OSError, ValueError):
        return []
    networks = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")]
    return list(addrs) if addrs and all(a.is_loopback or any(a in n for n in networks if n.version == a.version) for a in addrs) else []


def is_on_premises(url: str) -> bool:
    return bool(_addresses(url))


class _PinnedHTTP(http.client.HTTPConnection):
    def connect(self):
        host = f"[{self.host}]" if ":" in self.host else self.host
        addresses = _addresses(f"http://{host}:{self.port}")
        if not addresses:
            raise ValueError("LLM address is no longer on an approved private network.")
        # Connect to the validated numeric IP: no second DNS resolution.
        self.sock = socket.create_connection((str(addresses[0]), self.port), self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def connect(self):
        _PinnedHTTP.connect(self)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PinnedHTTP, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PinnedHTTPS, req, context=self._context)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("Redirects are disabled for the local LLM endpoint.")


def _schema(model: SemanticModel) -> dict:
    dims = list(model.dimensions)
    nullable = lambda s: {"anyOf": [s, {"type": "null"}]}
    return {
        "type": "object",
        "properties": {
            "answerable": {"type": "boolean"},
            "reason": {"type": "string", "maxLength": 300},
            # The quantity asked about, in the question's own words: checked so a measure the data doesn't have
            # ("satisfaction") is refused rather than answered with another one.
            "measure": {"type": "string", "maxLength": 80},
            # Bounded, so constrained decoding can't run a small model on until it hits its token limit.
            "metrics": {"type": "array", "maxItems": 3, "items": {"type": "string", "enum": list(model.metrics)}},
            "dimensions": {"type": "array", "maxItems": 3, "items": {"type": "string", "enum": dims}},
            "filters": {"type": "array", "maxItems": 6, "items": {
                "type": "object",
                "properties": {"dimension": {"type": "string", "enum": dims},
                               "op": {"type": "string", "enum": ["in", "not_in"]},
                               "values": {"type": "array", "minItems": 1, "maxItems": 20,
                                          "items": {"type": "string"}}},
                "required": ["dimension", "op", "values"]}},
            "time_range": nullable({"type": "object",
                                    "properties": {"start": {"type": "string"}, "end": {"type": "string"},
                                                   "label": {"type": "string"}},
                                    "required": ["start", "end", "label"]}),
            "time_grain": nullable({"type": "string", "enum": list(GRAINS)}),
            "compare": nullable({"type": "string", "enum": ["previous_period", "previous_year"]}),
            "explain": {"type": "boolean"},
            "order_dir": {"type": "string", "enum": ["asc", "desc"]},
            "limit": nullable({"type": "integer"}),
            "rank_dimension": nullable({"type": "string", "enum": dims}),
        },
        # Only what every answer needs: a required field is one a small model feels it must fill in.
        "required": ["answerable", "reason", "measure", "metrics", "dimensions"],
    }


def _system(model: SemanticModel, dimension_values: dict) -> str:
    lines = [
        "Translate the business question into a JSON query over the semantic model below.",
        "Use only listed metric, dimension and value names. Ranges are [start, end) in YYYY-MM-DD,",
        "relative to the 'Today' line. Set explain=true for 'why'/'what drove' questions.",
        "For 'top N <group> ... by <other groups>', set limit=N and rank_dimension to the ranked group.",
        "If the question can't be answered with this model, set answerable=false and give a short reason.",
        "Never drop part of the question: if it has a condition this JSON can't express (for example a threshold",
        "on a measure per person or group, such as 'people below 70% utilization'), set answerable=false.",
        "Words such as underutilized, overbooked, underperforming or at risk are thresholds per person or group:",
        "set answerable=false for them rather than answer the measure without the threshold.",
        "Only add a filter when the question names that value. Leave out any field the question doesn't ask for.",
        "When a 'Period' line is given, use exactly that time_range.",
        "Examples (Today: 2026-12-04):",
        'Q: revenue by practice last quarter  [Period: Last quarter = 2026-07-01 to 2026-10-01]',
        'A: {"answerable": true, "reason": "", "metrics": ["<a revenue metric>"], "dimensions": ["<a group>"], '
        '"time_range": {"start": "2026-07-01", "end": "2026-10-01", "label": "Last quarter"}}',
        'Q: how many people were underperforming last month and why?',
        'A: {"answerable": false, "reason": "\'Underperforming\' means a threshold on a measure per person, which '
        'this query format can\'t express.", "metrics": [], "dimensions": []}',
        'Q: which people were below 60% of target in October?',
        'A: {"answerable": false, "reason": "Needs a threshold on a measure per person, which this query format '
        'can\'t express.", "metrics": [], "dimensions": []}',
        "Q: what's the office wifi password?",
        'A: {"answerable": false, "reason": "Not in the data.", "metrics": [], "dimensions": []}',
        f"Model: {model.label}. Metrics:",
    ]
    lines += [f"- {m['name']}: {m['label']}. {m.get('description', '')}" for m in model.metrics.values()]
    lines.append("Dimensions (field names only; no data values are sent):")
    for d in model.dimensions.values():
        lines.append(f"- {d['name']}: {d['label']}.")
    lines.append("For a filter, copy the value exactly as the question writes it; it is checked against the data.")
    lines.append("'measure' is the quantity the question asks about, in the question's own words ('' if none).")
    return "\n".join(lines)


# Words that say how to measure, or what is being counted, rather than what: they don't name a measure.
_GENERIC = set("""score scores rate rates ratio level levels value values number numbers count counts total totals
average avg mean median share percent percentage amount amounts sum many much people person persons staff each
per with from over during last this month months year years week weeks quarter quarters day days time period
overall current recent highest lowest most least top bottom best worst below above under than less more their
our were was have has had which what when where also only just about the and for how avg all any who top got
did does are its""".split())


def _words(text: str) -> list:
    return [w for w in re.split(r"[^a-z]+", text.lower()) if len(w) >= 3]


def _same(a: str, b: str) -> bool:
    """Same word up to its ending, or one contains the other's stem: 'shipping'/'ship', 'underutilized'/'utilization'."""
    stem_a, stem_b = a[:5], b[:5]
    return stem_a == stem_b or (len(stem_b) >= 4 and stem_b in a) or (len(stem_a) >= 4 and stem_a in b)


def _tables(schema_text: str) -> str:
    return " ".join(re.findall(r"^- (\w+):", schema_text, re.M))


def unknown_measure(measure: str, model: SemanticModel, schema_text: str) -> str:
    """The words of `measure` that nothing in the data measures ('' when it is covered or names no measure).

    Deterministic and deliberately coarse: it only stops a measure with no matching column or governed definition at
    all (satisfaction, NPS), the substitution a small model makes most. It doesn't prove a query measures it."""
    # What is counted: "employee satisfaction" is about employees but measures satisfaction. Only counted things and
    # tables, not every breakdown: "shipping delay" is measured from the ship date even though ship mode is a breakdown.
    things = set(_words(_tables(schema_text)))
    for name in {m["counts"] for m in model.metrics.values() if m.get("counts")} & set(model.dimensions):
        d = model.dimensions[name]
        things.update(_words(" ".join([d["name"], d.get("label", ""), *d.get("synonyms", [])])))
    vocab = set(_words(schema_text))
    for m in model.metrics.values():
        vocab.update(_words(" ".join([m["name"], m.get("label", ""), m.get("description", ""), *m.get("synonyms", [])])))
    asked = [w for w in _words(measure) if w not in _GENERIC and not any(_same(w, t) for t in things)]
    if not asked or any(_same(w, v) for w in asked for v in vocab - things):
        return ""
    return " ".join(asked)


class LocalInterpreter:
    def __init__(self, model: SemanticModel, dimension_values: dict):
        self.model = model
        self.coverage = None  # (first, last) date in the data; the engine sets it
        self.url = os.environ.get("BI_LOCAL_LLM_URL", "").rstrip("/")
        self.model_name = os.environ.get("BI_LOCAL_LLM_MODEL", "")
        # Guarded SQL fallback for questions the governed definitions can't express. Only ever used when a local
        # model is configured; the answer is always marked Unverified.
        self.sql_fallback = os.environ.get("BI_SQL_FALLBACK", "1") == "1"
        self.error = None
        if self.url and not is_on_premises(self.url):
            self.error = f"BI_LOCAL_LLM_URL {self.url} is not on a private network; refusing to send questions there."
            self.url = ""
        self.schema = _schema(model)
        self.system = _system(model, dimension_values)
        # Recorded with every model-read answer, so the log says which instructions produced it.
        self.prompt_version = hashlib.sha256(json.dumps([self.system, self.schema], sort_keys=True).encode()
                                             ).hexdigest()[:12]

    @property
    def available(self) -> bool:
        return bool(self.url and self.model_name)

    def _covers(self) -> str:
        """So relative dates aren't counted from today when the data stopped years ago."""
        return f"The data covers {self.coverage[0]} to {self.coverage[1]}.\n" if self.coverage else ""

    def interpret(self, question: str, context: SemanticQuery | None = None,
                  today: dt.date | None = None) -> tuple:
        """Return (SemanticQuery | None, message). None means 'not answerable'."""
        today = today or dt.date.today()
        user = f"Today: {today.isoformat()}\n" + self._covers()
        period, _ = parse_time(question.lower(), today, self.coverage)
        if period is not None:  # dates are the rules' strength: work them out here rather than ask the model
            user += f"Period: {period.label} = {period.start} to {period.end}\n"
        if context is not None:
            user += f"Previous query: {json.dumps(context.to_dict())}\n"
        user += f"Question: {question}"
        data = self._chat(self.system, user, "semantic_query", self.schema)
        if not data.pop("answerable", True):
            return None, data.get("reason") or "That isn't something the data model covers yet."
        data.pop("reason", None)
        missing = unknown_measure(str(data.pop("measure", "") or ""), self.model, "")
        if missing:  # the model picked a governed measure for something the data doesn't measure
            return None, (f"This data has nothing that measures {missing}, so I haven't answered with a different "
                          "measure in its place.")
        query = SemanticQuery.from_dict(data)
        if period is not None:
            query.time_range = period
        elif ALL_TIME.search(question.lower()):  # "all time": no period, not one the model makes up
            query.time_range = None
        elif query.time_range is not None and not TIME_WORDS.search(question.lower()):
            # A period the question never mentions ("Today", "This period") is made up: keep the conversation's
            # period, or none.
            query.time_range = context.time_range if context is not None else None
        return query, ""

    # ---- guarded SQL fallback ------------------------------------------------

    def draft_sql(self, question: str, schema_text: str, dialect: str, today: dt.date | None = None,
                  failed: tuple | None = None) -> tuple:
        """Ask the local model for one read-only SELECT. Returns (sql | None, note).

        The model sees table and column names plus the governed metric definitions, never data rows.
        Whatever it returns is untrusted: sqlguard checks it before anything runs. ``failed`` is (sql, error) from
        an earlier draft that was blocked or didn't run, so the model can correct it once.
        """
        today = today or dt.date.today()
        system = "\n".join([
            f"Write one read-only {'PostgreSQL' if dialect == 'postgres' else 'SQLite'} SELECT statement that answers",
            "the business question using only the tables and columns below. No comments, no semicolons,",
            "no data changes. Prefer the governed definitions when a measure matches one. Keep results small by",
            "aggregating. Use LIMIT only when the question asks for a top or bottom N; never cut a 'how many' or",
            "'which' list short (the app caps rows itself). If the question can't be answered from these tables,",
            "set answerable=false. 'note' is one plain sentence describing what the query computes.",
            "Dates: compare with quoted 'YYYY-MM-DD' strings as column >= 'start' AND column < 'end'.",
            "A threshold per person or group (for example 'underutilized', 'below 70%'): GROUP BY that person or group,",
            "compute the measure with its governed definition, and filter it in HAVING. If the question gives no",
            "threshold, pick a sensible one, use it in HAVING and state it in 'note'. For 'how many', list the",
            "matching people or groups with their measure rather than only a count, so the answer can be checked.",
            "Measure names and labels are not columns: write the definition's expression itself, in SELECT and again",
            "in HAVING (for example HAVING SUM(t.a) * 1.0 / NULLIF(SUM(t.b), 0) < 0.7).",
            "'measure' is the quantity the question asks about, in the question's own words ('' if it only lists or",
            "counts things). If no column or definition below measures it (for example satisfaction, when there is",
            "no satisfaction data), set answerable=false. Never answer with a different measure in its place.",
            schema_text,
        ])
        schema = {"type": "object", "properties": {"measure": {"type": "string", "maxLength": 80},
                                                   "answerable": {"type": "boolean"}, "sql": {"type": "string"},
                                                   "note": {"type": "string", "maxLength": 300}},
                  "required": ["measure", "answerable", "sql", "note"]}
        user = f"Today: {today.isoformat()}\n" + self._covers()
        period, _ = parse_time(question.lower(), today, self.coverage)
        if period is not None:
            user += f"Period: {period.label} = {period.start} (inclusive) to {period.end} (exclusive)\n"
        user += f"Question: {question}"
        if failed is not None:
            user += (f"\nYour previous query didn't work.\nQuery: {failed[0][:2000]}\nError: {failed[1][:300]}\n"
                     "Return a corrected query.")
        data = self._chat(system, user, "sql_draft", schema)
        if not data.get("answerable", True) or not str(data.get("sql") or "").strip():
            return None, str(data.get("note") or "")
        missing = unknown_measure(str(data.get("measure") or ""), self.model, schema_text)
        if missing:  # a small model will otherwise answer "satisfaction" with utilization
            return None, (f"This data has nothing that measures {missing}, so there is no query to write "
                          "(the model would have answered with a different measure).")
        return str(data["sql"]), str(data.get("note") or "")[:300]

    def _chat(self, system: str, user: str, name: str, schema: dict) -> dict:
        if not is_on_premises(self.url):
            raise ValueError("LLM endpoint is not private.")
        body = {
            "model": self.model_name,
            "temperature": 0,
            "max_tokens": 768,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_schema", "json_schema": {"name": name, "schema": schema}},
        }
        req = urllib.request.Request(f"{self.url}/v1/chat/completions", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _HTTPHandler(), _HTTPSHandler(), _NoRedirect())
        with opener.open(req, timeout=TIMEOUT_SECONDS) as resp:
            raw = resp.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("LLM response exceeds its size limit.")
            return json.loads(json.loads(raw)["choices"][0]["message"]["content"])
