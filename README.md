# Conversational BI over a semantic layer

A local proof of concept for senior stakeholders, using **synthetic data only**. Ask about utilization, revenue and delivery in plain English, with
no SQL. You get an instant answer, a chart and the result set. Ask *why* something changed and it explains what
happened and which measured factors contributed. Driver decompositions do not by themselves prove causation.

```
"Why did utilization drop last month?"

WHAT HAPPENED   Utilization fell 4.6 pts, from 77.7% in August 2026 to 73.1% in September 2026.
                Billable hours were up 13.5% while available hours were up 20.6%.
HOW             Before this, utilization had been steady at 75.7%–77.7% for 5 months, so this is a break
                from the pattern, not a long slide.
WHY             The change is concentrated by region. India (-3.2 pts, 70% of the change): utilization went
                from 79.9% to 70.7%… By practice, the biggest factor is Data & AI (-3.4 pts).
```

## Principles

- **On-premises only.** Rules-only questions stay on this machine. An enabled local model receives questions, structured context and bounded dimension-value candidates. The built-in interpreter is a rules
  engine. An optional LLM must be self-hosted. Its transport pins a validated private IP, disables redirects and proxies, and limits response size.
- **Asks instead of guessing.** Vague measures ("performance", "hours"), values that match more than one thing,
  vague periods ("recently"), and "why" questions with no period all get a clarifying question with one-click
  answers.
- **Real-time.** Every question queries the source live, with no result cache. CSV and Excel files reload as
  soon as they change. Each answer shows when it was computed, and the header shows when the data last changed.
  Use Refresh to rerun an answer; freshness metadata updates automatically.
- **Governed.** Metrics are defined once in a semantic model. Nothing writes free SQL: questions become a
  structured query that is validated and compiled with bound parameters.

## Run it

Use Python 3.12+ for a new environment (3.9 remains tested for existing local setups). The API uses FastAPI, Pydantic and Uvicorn; the built-in demo needs no database server or API key.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
./run.sh
```

Open http://127.0.0.1:8765. The first run builds a demo professional-services dataset: 132 consultants, 5
practices, 12 clients, and daily timesheets since January 2025. Late timesheets for the last few working days
keep arriving every few seconds, so the numbers move as you watch. Two events are built in so "why" questions
have real answers: a large Data & AI engagement ended on 31 August 2026, and 18 junior hires joined in India
on 1 September.

A second demo source, **Superstore Retail**, holds the fictional Superstore sample: 9,994 order lines and 296
returns from 2018–2021 (`samples/superstore/`). It is a static snapshot, built into SQLite on first run, and its
model adds profit margin, average order value and a per-order return rate (returns join to orders). Its totals
match the published Superstore figures ($2,297,201 sales, $286,397 profit). Ask with explicit years, e.g.
"Why did profit change in 2021 vs last year?".

To run Superstore on **PostgreSQL** instead, set `BI_DEMO_POSTGRES_URL`. The sample is loaded into its own
`bi_demo_superstore` schema (only when missing or changed) and queried read-only. With nothing installed,
`embedded` starts a private local PostgreSQL:

```bash
.venv/bin/python -m pip install "psycopg[binary]>=3.2,<4" pgserver
BI_DEMO_POSTGRES_URL=embedded ./run.sh
```

```bash
.venv/bin/python -m unittest discover -s tests     # PostgreSQL checks run on an embedded server when pgserver is installed
```

`tests/test_edge_cases.py` loads one set of tricky records as a **SQLite database, a CSV export and an Excel
workbook** and asks every question of all three. Each answer must match totals computed straight from the records.
The records cover Unicode and punctuation in names, an injection-shaped value, the same word in two dimensions,
leap day, zero capacity, negative and very large revenue, future dates and empty months. Separate files cover
semicolon/European CSVs, tab-separated files, booleans, SQL-keyword column names, Excel formulas and sparse cells,
and empty or header-only uploads. The fixtures live in `tests/fixtures/edge/`; regenerate them with
`python3 tests/edge_data.py`. Test runs generate their fixtures in temporary directories.

## Connect synthetic data

| Source | How |
|---|---|
| **CSV / Excel** | Open the source button in the header, confirm the file is synthetic and choose **Add a CSV or Excel file**, or start with `BI_SOURCE_CLASSIFICATION=synthetic BI_SOURCE=/path/mock.xlsx ./run.sh`. Types (dates in most formats, `$1,234` amounts, `45%`) and a semantic model are inferred automatically. If the file has billable and available/capacity hours, **utilization** is created as a governed ratio. The draft model is saved as `<file>.semantic.json` for you to refine: add synonyms there and they are used on the next load. A sheet with a start/end date pair (Start Date / End Date, Leave From / Leave To) is read as bookings: each one counts on every working day (Mon–Fri) it covers, with measures for days, people and bookings. |
| **SQLite** | `BI_SOURCE_CLASSIFICATION=synthetic BI_SOURCE=/path/mock.db BI_MODEL_FILE=semantic/your_model.json ./run.sh` |
| **PostgreSQL** | `.venv/bin/python -m pip install "psycopg[binary]>=3.2,<4"`, then `BI_SOURCE_CLASSIFICATION=synthetic BI_SOURCE=postgresql://user@host/mock_db BI_MODEL_FILE=… ./run.sh`. Read-only session. **Live integration runs in CI; locally skipped unless `BI_TEST_POSTGRES_URL` is set.** |

Uploaded files are stored in `data/synthetic/uploads/`. Imports require `X-Data-Classification: synthetic` (the UI sends it after you check the declaration). Only uploads with a synthetic classification sidecar return after a restart. Re-uploading the same name replaces it after validation.

Old `data/uploads/` files are not automatically loaded or labelled synthetic. Re-import mock files through the UI. This declaration does not inspect files for personal data: use fabricated records only. The current profile rejects `BI_DATA_CLASSIFICATION` values other than `synthetic`.

### Metric contracts

Each shipped model has a `governance` block and a `contract` on every metric. The contract states what the number
means:

- `aggregation`: `sum`, `ratio`, `distinct_count` or `average`
- `unit` (currency, hours, count, ratio)
- `denominator` for a ratio
- `counts_once` for a distinct count
- `nulls`: aggregates skip blanks; a zero denominator gives a blank, never 0

The governance block holds the model's grain, calendar (Gregorian, ISO weeks, fiscal year starting January), currency,
freshness rule, version and `owner` (`null`: unassigned; the demo's definitions have no business owner).

The model's `status` is one of:

- `draft`: inferred or unreviewed. Answers say so. A model without a `governance` block, or with the importer's
  `draft` flag, is always a draft.
- `demo`: complete contracts, synthetic data only.
- `approved`: also needs `owner`, `approved_by` and `approved_at`.

A non-draft model whose contracts are missing or disagree with its SQL fails to load. Examples: a `SUM` called a
ratio, a ratio marked additive, a join with no `cardinality`, a calendar the compiler doesn't implement.

`governance.reviewed_definitions` is a fingerprint of everything that changes a number: metric, dimension, join and
time SQL plus the contracts. Labels and synonyms don't count. If the definitions change without that fingerprint
being updated:

- the health check reports a `review` warning, and the status becomes `degraded`
- every answer carries a note that the definitions changed since review

Answers, the catalog and CSV exports carry `definitions: {version, status, review_pending}`.

### Model health check

When a source connects, the agent checks its semantic model against the database. All checks are read-only:

- every metric, breakdown, join, the time field and the freshness query still runs
- every join to a lookup table still finds **one row per key**. A repeated key would multiply rows and inflate totals
- columns that metrics add up still hold numbers (SQLite and CSV/Excel caches would add up text as zero)
- each table's columns are compared with the last accepted snapshot (`<BI_DATA_DIR>/health/<source>.schema.json`), so
  renamed, dropped, retyped or new columns are reported

It runs again **while the app is running**: every `BI_HEALTH_INTERVAL` seconds (default 300, `0` turns the timer off),
whenever a CSV/Excel source changes, and straight after the database refuses a governed query. Each new problem
is logged once, and recovery is logged too.

Every report has a `status`:

- `healthy`: no findings.
- `degraded`: warnings only; questions still run.
- `unhealthy`: at least one definition is broken.
- `unknown`: the check itself couldn't run.

An `unknown` check is reported with `ok: false` and an error, never as healthy.

**Questions keep running through simple changes:**

- **Renamed columns are followed.** A column the model uses that has disappeared is read under its new name when
  the model declares it (`"column_aliases": {"clients.industry": ["sector"]}`), when an earlier check learned it,
  or when exactly one new column in the same table has the same type and the same values. Values are compared as
  12-character hashes of a sample, never stored as data. A question that fails mid-run because of a rename is
  re-checked and answered in the same request. Each answer that relies on a rename says so, until the model is
  updated. If two columns could match, nothing is guessed.
- **A broken breakdown is left out, not fatal.** "Revenue by industry and practice" answers by practice and says
  *"I couldn't split it by industry: that field no longer matches the database."* "Why" questions skip the broken
  breakdown. A broken **filter** or **metric** still blocks, because answering without it would give a different
  number.

A broken definition doesn't stop the source from loading. Questions that use it get a plain "the semantic model needs
review" message, and everything else keeps working. A broken date field blocks only questions with dates. The header
dot turns red and the source list names what broke. Warnings (schema changes that break nothing yet) don't block
answers. New columns are reported once and accepted. Removed or retyped columns keep being reported until someone
reviews the model and accepts the new schema. A broken model is never accepted. A join that is meant to repeat keys can
be declared `"cardinality": "many"`.

Run it on a schedule or before a release (exit code 1 when anything is broken):

```bash
.venv/bin/python -m bi.health                     # every connected source
.venv/bin/python -m bi.health delivery            # one source
.venv/bin/python -m bi.health --accept delivery   # after reviewing a schema change: make it the new baseline
```

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `BI_SOURCE` / `BI_MODEL_FILE` | | Synthetic source and its semantic model (see above) |
| `BI_DATA_CLASSIFICATION` | `synthetic` | This release supports the synthetic demo profile only |
| `BI_SOURCE_CLASSIFICATION` | unset | Required value `synthetic` when `BI_SOURCE` is configured |
| `BI_DEMO` | `1` | `0` hides the demo dataset |
| `BI_LIVE` / `BI_LIVE_INTERVAL` | `1` / `8` | Demo live feed of late timesheets, then up to 200 small corrections per run, and seconds between batches. Both reach only the open (current) month: earlier months are closed and never change, and answers that include the open month say so (`governance.period_close`). `0` freezes the data. |
| `BI_LOCAL_LLM_URL` / `BI_LOCAL_LLM_MODEL` | off | Optional **self-hosted** model (Ollama, vLLM, LM Studio) for unusual phrasings. Private-network addresses only. Regression tests use a stand-in OpenAI-compatible server; manually tried with Ollama `llama3.1:8b` on an Apple M5 (see *Local model* below). |
| `BI_LOCAL_LLM_TIMEOUT` | `30` | Seconds to wait for one model reply. Each drafted query still gets its own statement deadline, however long the model took. |
| `BI_SQL_FALLBACK` | `1` | Only applies when a local model is set (`BI_LOCAL_LLM_URL`). If the built-in rules can't read a question (no confident reading, words they can't apply, or no measure found), the model first reads it into the governed query, which is checked and compiled like any other. If even that can't express it (for example "people below 70% utilization"), the model writes one SELECT from table and column names (never data rows). It must pass `bi/sqlguard.py` and the database's own checks, and runs read-only under the statement deadline with a 200-row cap. The answer is marked **Unverified**: these limits bound what the query can touch, not whether it is right. A genuine choice (which meaning of "performance") is still asked. `0` turns drafting off. |
| `BI_HEALTH_INTERVAL` | `300` | Seconds between automatic model health checks while running; `0` turns the timer off |
| `BI_DEMO_POSTGRES_URL` | off | Runs the Superstore demo on PostgreSQL (a URL, or `embedded`) |
| `PORT` / `BI_HOST` | `8765` / `127.0.0.1` | Where the server listens. `BI_HOST` must be a loopback address: the demo has no authentication |
| `BI_DATA_DIR` | `data/synthetic/` | Demo database, uploads, cache and the question log |

### Local model (Ollama)

```bash
brew install ollama && ollama serve          # or: brew services start ollama
ollama pull llama3.1:8b                      # about 4.9 GB
BI_LOCAL_LLM_URL=http://127.0.0.1:11434 BI_LOCAL_LLM_MODEL=llama3.1:8b ./run.sh
```

What was seen on an Apple M5 with 16 GB (synthetic data, manual runs, not a benchmark): a governed reading takes about
3–6 s and a drafted query about 8–16 s. A small model can still misread a question (for example dropping a filter it
was given) and can write a query that doesn't run; the app gives it one chance to correct a draft that is blocked or
fails, then stops. Drafted answers stay **Unverified**: check the SQL shown with them.

## What a user can do

- **Ask:** "Utilization by practice last month", "Top 5 clients by revenue year to date", "Monthly utilization
  trend", "Average bill rate by grade", "How many consultants in India".
- **Ask why:** "Why did utilization drop last month?", "What drove the change in revenue this quarter?". The
  answer is split into what happened, how it happened (trend with the compared periods shaded) and why (a driver
  chart you can switch between practice, region, grade and so on).
- **Follow up:** "now by region", "what about India?", "show revenue instead" (keeps the filters and top N),
  "and the month before?", "what happened next month?" (counted from the period on screen), "how did that compare
  to last year?", "why?".
- **Compare and span periods:** "August 2026 vs September 2026", "how did utilization change from Q2 to Q3",
  "revenue from August to October 2026", "between 1 Aug and 30 Sep", "H1 2026", "FY2025", "week of 21 December".
  A comparison runs a period against the one just before it or the same period a year earlier; others are explained,
  not guessed. A date that doesn't exist ("29 February 2026") is refused.
- **Leave trackers count approved bookings** when the file has a Status column with Approved in it. The answer says
  so; ask for "all statuses", "including pending", or name a status to change it. Set `"default_filters": []` in the
  file's `.semantic.json` to turn this off.
- **Mark answers right or wrong:** each answer has Right / Wrong buttons (with an optional note). Feedback is saved on
  this machine in `data/synthetic/feedback.jsonl`. The **?** dialog downloads it, and per-day usage counts (no question
  text), as CSV files for the pilot owner.
- **Know what can't be answered:** budget, forecast and target questions are declined plainly, a partial name
  ("Juniper") is offered as a choice, and a status question with no period ("how is utilization doing?") uses the
  latest full month against the month before, and says so.
- **Answer clarifying questions** with one click.
- **Make custom breakdowns instantly** with the breakdown, trend, metric and compare controls. Click any table
  value to drill into it.
- **Export with its caveats:** the CSV download starts with the answer's status (governed or Unverified), the
  question, source, answer time, data "as of" time, the interpreter and language model when one was used, whether
  the rows are complete, any left-out breakdowns and every note. Then come a blank line and the table.
- **Trust it:** chips show what was understood, **Show steps** lists every step taken (source, interpretation,
  compiled SQL, read-only run, narration) followed by the exact SQL, and each answer shows its "as of" time. The
  open/closed choice is remembered.
- **Go beyond the model, carefully:** with a local model configured, a question the built-in rules can't read goes
  to the model. It is first read into the governed query (the answer then starts "Read by the on-prem model as …").
  A measure the data doesn't have ("satisfaction") and a value it doesn't have are refused, not swapped. When the
  governed definitions can't express a question, **Something else: let the on-prem model try** is offered; only if
  you pick it does the model draft a guarded query, and the answer is clearly marked Unverified. The model is sent
  the question and field names only, never data values. A blocked draft shows what was refused and why.
  Without a local model, the agent names the words it couldn't apply and asks you to rephrase.
- **Start from examples:** sample questions come from the dataset's semantic model through `/api/samples`, rotate
  in the input placeholder (Alt + Enter accepts one) and appear as starter cards on an empty screen.

## How "why" works

The change between two periods is split across the groups of every relevant dimension, and the dimension
where the change is most concentrated leads the explanation.

- **Additive metrics** (revenue, hours): each group's contribution is its own change. The contributions add up
  exactly to the total change.
- **Ratios** (utilization = billable ÷ available, margin, bill rate): each group's contribution is split into
  - a **rate effect**: the group's own utilization moved, and
  - a **mix effect**: capacity shifted toward a group that runs above or below average. New joiners on the bench
    are the classic case.

  These also add up exactly to the total change, in percentage points.

A metric can list the dimensions worth explaining it by (`explain_by` in the model). Utilization is explained by
practice, region, grade and consultant, because "by client" only restates that the bench isn't billed.

## Layout

```
bi/semantic.py      semantic model, SemanticQuery, validator, SQL compiler (SQLite + Postgres dialects)
bi/parser.py        rules interpreter: periods, top-N, filters, follow-ups, why-intent, ambiguity detection
bi/engine.py        orchestration: clarify / query / explain, freshness, question log
bi/explain.py       driver analysis (additive and rate/mix decomposition) and the what/how/why narrative
bi/narrate.py       plain-English answers, interpretation chips, suggestions
bi/sources.py       SQLite, PostgreSQL, CSV/Excel sources (file reload on change)
bi/xlsx.py          stdlib .xlsx reader
bi/autosemantic.py  draft a semantic model from a file's columns
bi/llm.py           optional on-prem LLM adapter with a private-network guard
bi/data.py          demo dataset and live timesheet feed
bi/superstore.py    Superstore sample loader (static snapshot; SQLite or PostgreSQL)
bi/health.py        model health check: definitions still run, joins stay one-to-one, schema changes
bi/sqlguard.py      safety checks for SQL drafted by the local model (fallback only)
bi/config.py        immutable synthetic-demo settings
bi/contracts.py     Pydantic request contracts
bi/registry.py      source registry and lifecycle bootstrap
bi/service.py       structured query and upload use cases
bi/server.py        FastAPI app factory, request boundary and static UI
semantic/           semantic models
web/                UI (vanilla HTML/CSS/JS, no build step)
```

## API

| Method | Path | Body | Returns |
|---|---|---|---|
| GET | `/api/datasets` | | available datasets |
| GET | `/api/samples?dataset=` | | sample questions (shuffled) |
| GET | `/api/model?dataset=` | | measures, dimensions and values, plus freshness |
| GET | `/api/freshness?dataset=` | | when the data last changed, coverage |
| GET | `/api/health` | | liveness only: the process is up. It says nothing about the data |
| GET | `/api/ready` | | readiness: `200` when every source's model is `healthy` or `degraded` and its question log is being written; otherwise `503`, with each source's `status` and `audit` |
| GET | `/api/model/health?dataset=&refresh=` | | the model health check: `ok`, `status`, error and warning counts, findings, and `audit` (`ok`, `failing` or `disabled`, with failed-write count). `refresh=true` runs it again |
| POST | `/api/ask` | `{dataset, question, context?, context_dataset?, clarifications?}` | `type` of `result`, `explain` or `clarify`, plus the `dataset` that answered. `dataset: "auto"` routes the question to the source whose measures match it, and asks which source to use when several fit. |
| POST | `/api/query` | `{dataset, query}` | runs a structured query (custom breakdowns) |
| POST | `/api/upload` | raw file, `X-Filename` and `X-Data-Classification: synthetic` headers | adds a CSV/Excel dataset |
| POST | `/api/feedback` | `{verdict: "right"\|"wrong", note?, question?, answer?, dataset?, answer_type?, engine?, definitions?, query?}` | saves a pilot user's verdict on this machine |
| GET | `/api/export/feedback.csv` | | every saved verdict, spreadsheet-safe |
| GET | `/api/export/usage.csv` | | questions per day by outcome, and verdicts per day; no question text |

The versioned API schema is available at `/api/openapi.json`. Invalid request fields return 422; malformed JSON returns 400; oversized bodies return 413. Responses never echo invalid submitted values.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the current design and real-data transition boundary, and [docs/BEST_PRACTICES.md](docs/BEST_PRACTICES.md) for taking this from POC to production.


## QC gates

Run the backend, HTTP/import regressions and frontend behaviour checks before merging:

```bash
.venv/bin/python -m unittest discover -s tests -v
node tests/test_ui.cjs
.venv/bin/python -m pip install 'ruff>=0.8,<1'
.venv/bin/ruff check bi tests
.venv/bin/python -m bi.health
```

The GitHub workflow repeats these on Python 3.9, 3.12 and 3.13, and runs a separate synthetic PostgreSQL service.

**Manager question accuracy (REQ-09).** `.venv/bin/python tests/evaluate_questions.py` asks every case in
`docs/evaluation/manager_questions.json` (single questions and follow-up chains) on freshly built synthetic data and
checks each answer against SQL written by hand on the raw tables. It prints the pass rate for the rules alone and,
when `BI_LOCAL_LLM_URL` is set, with the model, listing each failure, and writes `manager_results.csv` and
`manager_run.json`. `tests/test_manager_questions.py` runs the same set as a test. Add the agreed pilot questions to
the JSON file.

**Scenario evaluation.** `docs/evaluation/scenarios.csv` holds the architecture assessment's 200 stable scenario IDs.
Each is linked to the regression tests that check it on the synthetic fixtures, or to none, with any gap stated.
`.venv/bin/python tests/evaluate_scenarios.py` runs the linked tests and writes `scenario_results.csv` and
`scenario_run.json`, which records the commit, runtime, definition versions and a summary per gate. A scenario with no
linked test, or a skipped one, stays **Not Tested**. This is code-level synthetic evidence only. It isn't live-model,
load, penetration or legal validation.

**Local latency baseline.** `.venv/bin/python tests/benchmark.py [runs]` asks every sample question one at a time and
prints p50/p95 latency per dataset with the machine it ran on. It describes this machine and the synthetic fixture
sizes only; it is not a capacity claim.
For local PostgreSQL integration, install `pgserver` (an embedded server starts for the tests) or set
`BI_TEST_POSTGRES_URL` to a **disposable test database** where the test account can create and drop a randomly
named schema. These checks do not certify production capacity or validate a live LLM's
interpretation accuracy. See [docs/QC_IMPLEMENTATION.md](docs/QC_IMPLEMENTATION.md) for the audit-to-check mapping.

Safety and data contracts:

- Unsupported question conditions trigger clarification. Invalid ranges and unknown source IDs fail explicitly.
- Comparisons rank the **current** groups, then look up prior values for those same groups. Prior-only groups are
  outside this view. Driver analysis includes both periods; unsupported non-additive metrics require a denominator.
- Inferred models are **drafts**. Review aggregation, currency, date field and weighting in the generated model
  before business use. Bill/unit prices default to unweighted averages; this may not match your business definition.
- Numeric import treats a single comma followed by three digits as a thousands separator, and a comma followed by
  one/two digits as a decimal separator. Ambiguous locales still need a reviewed export; there is no locale chooser.
- Imports reject invalid typed cells instead of silently converting them to blanks. CSVs are limited to 100,000
  rows and 256 columns. Excel additionally limits sheets, expanded archive size, compression ratio and total cells.
- Uploads validate a staged replacement before activating it. Model sidecars use `<file>.csv.semantic.json` or
  `<file>.xlsx.semantic.json`, so extensions and source IDs stay separate. Older sidecars should be reviewed and
  migrated to these names; they are not automatically reused.
- Questions use coherent read snapshots. SQL work has a 10-second limit: the SQLite progress handler for each read
  snapshot, and `statement_timeout` on PostgreSQL. Work past it is stopped in the database, not just abandoned by the
  web layer. The answer then says it ran past its time limit (`timed_out: true`), returns no rows, and doesn't
  trigger a model re-check. HTTP concurrency is capped at 16 with request read timeouts. These are local-demo
  limits, not measured capacity guarantees.
- File schema changes require reimporting/reviewing the model. The last good cache is preserved on failure.
- Default logs omit raw questions, filters and errors, use private permissions and rotate at 5 MB (one previous file).
  `BI_LOG_QUESTIONS=1` enables sensitive question/query logging for local evaluation; manage retention accordingly.
- The local model has a 768-token output cap and a 1 MB response cap; redirects, environment proxies and link-local
  destinations are refused. Network egress rules remain necessary for deployment assurance.
- **Local only.** There is no authentication, so the server binds to this machine only. `BI_HOST` must be a loopback
  address, `BI_ALLOW_NETWORK=1` is refused, and `BI_ALLOWED_HOSTS` may name only `localhost`, `127.0.0.1` or `::1`.
  Serving it more widely needs an identity and authorization boundary first (see `docs/PLATFORM_IMPROVEMENT.md`,
  Phase 4).

Automatic import approval, SSO, measured load capacity and full browser accessibility certification remain future
pilot work. The application remains intended for a supervised local demo with synthetic data.
