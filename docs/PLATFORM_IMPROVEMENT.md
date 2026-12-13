# Platform improvement log

This log covers the sequential, risk-first improvement work driven by `Platform_Improvement_Master_Prompt.md` and the
architecture assessment workbook (`Conversational_BI_Architecture_Assessment.xlsx`, initial review dated
4 December 2026). The workbook is a point-in-time review. Each finding below was re-checked against the code before
anything changed. Evidence labels:

- **confirmed code behaviour:** read in the current source
- **reproduced test result:** a test run here showed it
- **documented limitation:** stated in the docs, not a defect
- **hypothesis:** plausible but not shown
- **recommendation:** proposed, not built

The platform remains a **local, synthetic-data demo**. Nothing here authorizes real, personal, employee or financial
data, network exposure, or any claim of GDPR or EU AI Act compliance.

## Phase 0: baseline and scope lock

### Environment and commands (4 December 2026)

| Check | Command | Result |
|---|---|---|
| Runtime | `.venv/bin/python --version` | Python 3.9.6, macOS (inside the CI matrix: 3.9, 3.12, 3.13) |
| Backend suite | `.venv/bin/python -m unittest discover -s tests` | `Ran 195 tests`, `OK`, 0 skipped. The Postgres tests ran against the embedded `pgserver` |
| Frontend checks | `node tests/test_ui.cjs` | 17 behaviour checks passed |
| Lint | `.venv/bin/ruff check bi tests` | All checks passed |
| Semantic health | `.venv/bin/python -m bi.health` | delivery OK, superstore OK, 0 errors, 0 warnings |
| CI on `main` | `gh run list --branch main` | Run 47311134476 (merge of PR #3) passed: regression 3.9/3.12/3.13 and postgres |

### Assessment findings re-checked

| ID | Assessment finding | Status now | Evidence |
|---|---|---|---|
| F-001 | No identity or authorization | **Confirmed** (documented limitation) | `bi/server.py` routes take no principal; README and ARCHITECTURE say there is no SSO or RBAC |
| F-002 | Fallback SQL bypasses the governed contract | **Confirmed** code behaviour | `bi/llm.py`: `BI_SQL_FALLBACK` defaults to `1`. In `Engine.ask`, a question the rules can't read (confidence 0), or one the local model can't map, runs `_fallback` **without a user action** whenever a local model is configured. Without `BI_LOCAL_LLM_URL` the fallback is inert |
| F-003 | The row cap doesn't bound query work | **Partly confirmed** | `MAX_ROWS` caps returned rows only. A statement deadline does exist: the SQLite progress handler and Postgres `statement_timeout=10000` in `bi/sources.py`. There is no cost or plan budget |
| F-004 | The Unverified marker doesn't travel with exports | **Confirmed** code behaviour | `web/app.js` `renderTable` CSV export writes column labels and rows only |
| F-005 | A health-check exception is success-shaped | **Confirmed** code behaviour | `Engine.check_health` `except` branch returns `ok: True, errors: 0`. The workbook's line numbers are stale; the behaviour is the same |
| F-006 | A telemetry write failure is silent | **Confirmed** code behaviour | `Engine._log` ends `except OSError: pass` |
| F-007 | Scenario quotas total 195, not 200 | **Confirmed** arithmetic | Catalogue: 9 categories × 15 + 2 × 20 + 2 × 10 = 195, plus 5 cross-cutting journeys (SC-196 to SC-200) = 200. The five cross-cutting scenarios are kept, pending owner approval (ASM-002, REC-001) |
| F-008 | Backend suite not clean (Python 3.14.2, Windows) | **Not reproduced** in a supported runtime | 195/195 pass on 3.9 locally and on the CI matrix. Windows and 3.14 stay outside the supported matrix and are untested here, so the Windows failures are neither confirmed nor ruled out (ASM-015) |
| F-009 | Provider and model quality unverified | **Confirmed** evidence gap | Only an OpenAI-compatible local adapter exists, tested against a fake endpoint |
| F-010 | Real-data readiness absent | **Confirmed** documented limitation | `bi/config.py` enforces the synthetic-only classification |

### Prioritized implementation items

1. **Phase 1 (F-002, F-003):** executable SQL fallback off by default, with any opt-in explicit and labelled.
2. **Phase 2 (F-004, F-005, F-006):** export trust metadata, non-success health states, readiness, and an audit-write
   health signal.
3. **Phase 3 (REC-003):** explicit metric semantics in the shipped models, validated and oracle-tested.
4. **Phase 4 (F-001, REC-002):** blocked on an identity-provider and policy decision that only the owner can make.

**Exit gate (Phase 0): Pass.** The baseline is reproducible, and the items above are confirmed. No application
behaviour changed in this phase.

## Phase 1: containment of ungoverned execution

**Prerequisites:** Phase 0 passed. No other prerequisite is needed.

**Paths traced:** there were three routes to `_fallback` in `Engine.ask`:

- the rules match nothing (confidence 0): ran the draft automatically
- the local model can't map the question (a refusal): ran the draft automatically
- the explicit `clarifications: {"draft": true}` choice

No other module calls `draft_sql` (checked with `grep`).

**Changes:**

- `bi/llm.py`: `BI_SQL_FALLBACK` now defaults to `0`.
- `bi/engine.py`: the two automatic routes now go through `_not_covered`. With the fallback off, the question is
  refused with a hint (`ok: false`). With it on, the user gets a `clarify` response
  (`ambiguity: "unsupported"`) whose only option is the explicit draft. Nothing is drafted or run until the user
  picks it. The explicit choice is refused server-side unless the fallback is on.
- Drafted answers keep `verified: false` and the "Unverified" label. They now also carry a note that the snapshot,
  table list, time limit and row cap bound what the query could touch, not whether it is correct.
- The governed compiler, the table allowlist and the read-only enforcement are unchanged.

**Tests** (`tests/test_fallback.py`):

- `DefaultOffTests` covers the default (`BI_SQL_FALLBACK` unset): no path, including an explicit HTTP draft
  request, sends a `sql_draft` request to the model or returns rows.
- With the fallback on, unknown questions get the offer but no draft runs.
- The draft carries its disclosure note.

**Results:**

| Check | Result |
|---|---|
| `python -m unittest discover -s tests` | `Ran 199 tests`, `OK` |
| `ruff check bi tests` | Passed |
| `node tests/test_ui.cjs` | 17 checks passed |

**Remaining risk:** F-003. With the opt-in on, a draft's database work is bounded only by the statement deadline
(10 s), not by a cost budget. It is documented in the README and stays opt-in for synthetic data only.

**Exit gate (Phase 1): Pass.** No unsupported or low-confidence request can run fallback SQL by default. The
tests prove it, and the README documents the exact behaviour.

## Phase 2: trust labels and answer-health semantics

**Prerequisites:** Phases 0 and 1 passed. This phase relies only on the Phase 1 response fields: `verified`,
`label` and `engine`.

**Changes:**

- **Exports** (`web/app.js` `exportCsv`): every CSV starts with a metadata block, then a blank line, then the table.
  The block gives:
  - the status: governed, Unverified with its label, or **Unknown** when no trust details came with the table
  - the question and the source
  - the answer time and the data "as of" time
  - the interpreter, plus the language model when one was used
  - whether the rows are complete, any left-out breakdowns, and every note

  Drafted and "why" tables pass their response in, so their trust details travel with them too.
- **Model provenance:** answers read by the local model (`engine` `local-llm` or `local-llm-sql`) now carry `model`
  (`bi/engine.py`).
- **Health states** (`bi/health.py`): each report has a `status` of `healthy`, `degraded`, `unhealthy` or
  `unknown`. A check that raised used to return `ok: true, errors: 0`. It now returns `health.unknown()`, which
  gives `ok: false`, status `unknown` and one error finding. Warnings added after the check (renames, unsure
  matches) also turn `healthy` into `degraded`. The CLI prints `UNKNOWN`, and the UI's source card says the check
  couldn't run.
- **Readiness** (`bi/server.py`): the new `GET /api/ready` returns `200` only when every source is `healthy` or
  `degraded` and its question log is being written; otherwise `503`. `GET /api/health` stays a liveness probe, and
  its role is now documented.
- **Audit signal** (`bi/engine.py` `_log`): a failed write still never blocks an answer. It now sets
  `engine.audit` to `failing` (with the failed-write count, time and exception type, never the question), logs the
  failure once, and logs recovery. `audit` is reported by `/api/model/health` and `/api/ready`. With no log path
  configured, it reads `disabled`, not `ok`. The privacy defaults are unchanged: question, query and error text are
  still left out unless `BI_LOG_QUESTIONS=1`.

**Tests:**

- `tests/test_health.py` `HealthStateTests` (5 tests): the healthy, degraded and unhealthy states; an injected
  check failure is `unknown`, gives `/api/ready` 503 and leaves `/api/health` at 200; readiness follows drift; a log
  that can't be written gives `failing` and 503, then recovers; no log configured gives `disabled`.
- `tests/test_ui.cjs` (7 new checks): export metadata for drafted, governed and missing-trust tables, and the health
  note for an unknown check.
- Test doubles updated for the new attributes: `test_qc` (`audit`) and `test_postgres` (`model_name`).

**Results:**

| Check | Result |
|---|---|
| `python -m unittest discover -s tests` | `Ran 204 tests`, `OK` |
| `node tests/test_ui.cjs` | 24 checks passed |
| `ruff check bi tests` | Passed |
| `python -m bi.health` | Both models OK |
| Browser, on the local preview | A CSV export showed the metadata block ahead of the table, and `/api/ready` returned 200 with both sources `healthy` and their logs `ok` |

**Remaining risk:**

- Governed queries still run while a source's health is `unknown`. They fail on their own if the database is
  unreachable. Whether to block them outright is a Phase 6 readiness decision.
- The audit log is a local, unauthenticated JSONL file. Identity-bound audit waits for Phase 4.

**Exit gate (Phase 2): Pass.** Exports carry their trust limitations, health-check failures are no longer
success-shaped, and the targeted regressions pass.

## Phase 3: governed semantic contracts and correctness

**Prerequisites:** Phases 0 to 2 passed. This phase relies on the health `status`, a Phase 2 interface, for the
review warning.

**Inventory.** Both shipped models (21 metrics, 4 joins) had SQL, a format and an `additive` flag. Each was
missing:

- a declared grain, unit or currency, calendar, null rule or owner
- a denominator for `avg_order_value` and `return_rate` (both computed inline)
- a version and join cardinality

**Changes:**

- `bi/semantic.py`:
  - `contract_problems`, `definitions_hash`, and `status`, `version` and `review_pending` on `SemanticModel`.
  - Non-draft models must carry complete contracts that are consistent with their SQL, or they fail to load.
  - Drafts can't be elevated silently: no governance block, or the importer's `draft` flag, means `draft`.
  - `approved` needs a named owner, approver and date. Nothing in this repository is approved.
- `semantic/professional_services.json` and `semantic/superstore.json`:
  - `governance` holds status `demo`, version `1.0.0`, `owner: null`, the grain, the calendar the compiler
    implements, the currency, the freshness rule, a note that no business owner has approved the definitions, and
    the reviewed-definitions fingerprint.
  - Each metric has a `contract`, and each join has `"cardinality": "many_to_one"`. The health check already
    verifies that the join keys are unique.
  - No metric SQL changed: numbers are identical to before.
- `bi/health.py`: a changed-since-review warning, which makes the status `degraded`.
- `bi/engine.py`: answers, explanations and the catalog carry `definitions`, plus notes for drafts and pending
  review.
- `web/app.js`: the CSV export adds a "Definitions" row.

**Tests** (`tests/test_contracts.py`, 15 tests):

- **Contract checks:** both shipped models have complete contracts; 13 incomplete or inconsistent contracts are
  rejected; inferred models stay drafts even with the flag removed; the fingerprint ignores wording but not meaning;
  changed definitions need review (health, answers and explanations); drafts are labelled; a zero denominator gives
  a blank, not 0 or an error.
- **Independent oracles** (hand-written SQL, not the model's):
  - all 21 metric totals
  - per-group values, additive rows adding up, and ratios weighted rather than averaged
  - the left join keeping bench time
  - period boundaries: start inclusive, end exclusive, and months adding up to the quarter
  - "why" totals and driver contributions summing to the oracle's change
- **Other:** `tests/test_ui.cjs` gains the Definitions export row. `tests/test_postgres.py`'s deliberately broken
  metric gains a contract so the test still reaches the health check it exercises.

**Results:**

| Check | Result |
|---|---|
| `python -m unittest discover -s tests` | `Ran 219 tests`, `OK` |
| `node tests/test_ui.cjs` | 25 checks passed |
| `ruff check bi tests` | Passed |
| `python -m bi.health` | Both models OK |

**Owner decision (not taken here):** detected column renames are still followed automatically, as built at the
user's request. Answers say so, and the health status is `degraded`. The master prompt asks that schema remaps
which could alter a result require review. Whether value-matched renames should instead block until someone
confirms them is a product-owner decision. Declared `column_aliases` are already reviewed by definition.

**Exit gate (Phase 3): Pass.** Every metric the demo uses has explicit, validated semantics. Unsupported definitions
fail to load, and drafts are labelled. The regression oracles pass. Business ownership and approval are absent by
design and recorded as `owner: null`.

## Phase 4: identity and server-enforced access boundaries

**Prerequisites:** Phases 0 to 3 passed.

**Findings** (confirmed in the code):

- There is no identity integration of any kind: no OIDC, SAML, SSO, session or principal in `bi/`, the
  configuration or the docs.
- Every route in `bi/server.py` is unauthenticated.
- The current boundary is local and synthetic-only:
  - The server binds to `127.0.0.1`, and Host checks are enforced.
  - Uploads must be declared synthetic.
  - `bi/config.py` refuses a non-loopback bind unless `BI_ALLOW_NETWORK=1` is set. That flag exposes the
    unauthenticated app and is **not** an access control.

**Exit gate (Phase 4): Blocked.** It needs owner decisions that the code can't make:

- **Identity provider and protocol** (OIDC or SAML, and which IdP), plus the claims to read. Owner: Security or
  the platform owner.
- **The authorization model:** who may see which dataset, rows and columns, and who may upload or export. This
  needs synthetic principals and policies agreed for the negative tests. Owner: data owners with Security.
- **Whether `BI_ALLOW_NETWORK=1` stays available** while there is no authentication. The master prompt says not to
  use network exposure as a workaround. Owner: the product owner.

Until these are decided, the platform stays a local, synthetic-only demo. Phases 5 to 10 aren't started, because
each depends on this boundary (the policy path, identity-bound audit, multi-user performance, provider review and
release).

### Phase 4 decision (4 December 2026)

The owner decided: **"For now keep it local."** Under the Phase 4 exit gate this is the permitted alternative to
building authentication: the feature stays explicitly blocked behind the local, synthetic-only boundary. To make that
boundary hold, rather than just being documented:

- `bi/config.py` now refuses every way of serving beyond this machine: a non-loopback `BI_HOST`,
  `BI_ALLOW_NETWORK=1` (the earlier opt-in, which exposed the app without a login), and any non-loopback
  `BI_ALLOWED_HOSTS` entry (which would let a proxy publish it).
- `tests/test_architecture.py` `test_network_and_configuration_are_explicit` covers each of these, both as direct
  settings and through the environment.
- The README and `docs/QC_IMPLEMENTATION.md` now say the app is local only.

The identity provider, the authorization model and negative isolation tests are **not built**. They stay open for
Security and the data owners before any shared or real-data use.

**Exit gate (Phase 4): Pass, as blocked behind the local boundary.** No authentication exists. Network exposure is
refused in code and tested. No real-data pilot is authorized.

## Phase 5: one governed query and validation path

**Prerequisites:** Phases 0 to 4 passed. Phase 4 passed with the decision to stay local, so there are no
authorization constraints for the query contract to carry. That is recorded rather than invented.

**Paths traced:** every number the app shows comes from `SemanticModel.compile`, which calls `validate` itself, so
validation can't be skipped. Callers: `semantic.run` and `run_ranked`, and `explain.py`. These cover:

- the rule reader (`Engine.ask`)
- the local model's structured reading (`LocalInterpreter.interpret` returns a `SemanticQuery`, not SQL)
- the UI's structured queries (`/api/query` to `Engine.query`)

Other statements executed in `bi/` use fixed or model-defined SQL only: freshness, dimension values, health probes
and importer setup. The one free-form path is the Phase 1 draft. It stays off by default, opt-in, labelled
Unverified, and separate from governed answers.

**Silent approximation found and fixed:** `validate` used to drop an `order_by` it didn't recognise and answer
anyway. A field the model doesn't have is now refused ("Unknown sort field"). A real field the edited query no
longer shows still falls back to the default order, which the existing UI edits rely on.

**Tests:**

- `tests/test_governed_path.py` (5 tests):
  - smuggled SQL in metric, dimension, filter, operator, sort and date fields, and an extra `sql` field, is all
    refused and the table is intact
  - an injection-shaped filter value is a bound parameter and never appears in the SQL
  - a model reading with an unknown metric or dimension is refused
  - a valid model reading compiles to exactly the same SQL and rows as the same query from the UI
  - a stale sort falls back, and an unknown sort is refused
- `tests/test_postgres.py`: the same parameter-binding and refusal checks on PostgreSQL. SQLite, CSV and Excel
  were already covered in `tests/test_edge_cases.py`.

**Results:**

| Check | Result |
|---|---|
| `python -m unittest discover -s tests` | `Ran 225 tests`, `OK`, with the Postgres tests run against embedded PostgreSQL |
| `node tests/test_ui.cjs` | 25 checks passed |
| `ruff check bi tests` | Passed |

**Exit gate (Phase 5): Pass.** Every governed answer uses the common validated contract, and the negative tests show
no bypass on SQLite or PostgreSQL. No policy layer exists (Phase 4), so "policy path" means the local,
synthetic-only boundary.

## Phase 6: reliable execution, recovery and audit

**Prerequisites:** Phases 0 to 5 passed. Phase 6 uses the Phase 2 readiness and audit signals.

**Reviewed:**

| Behaviour | Where | Finding |
|---|---|---|
| Liveness vs readiness | `/api/health`, `/api/ready` (Phase 2) | Separate. Readiness reflects model health and question-log writes |
| Statement deadline | `bi/sources.py` | SQLite: a progress handler per read snapshot (10 s). Postgres: `statement_timeout` (10 s). Work past the limit is stopped in the database, not just abandoned |
| Admission limit | `bi/server.py` | 16 concurrent requests, then 503. Already tested (`test_architecture`) |
| Connection cleanup | `use_case` | Connections close after every request |
| File reload | `FileSource` | A bad replacement keeps the last good file. Already tested (`test_qc`) |
| Retry | `Engine._after_failure` | At most one retry, and only when the re-check found a way to continue |
| Model calls vs snapshots | `Engine.ask` | The local model is asked before any snapshot opens. Snapshots hold no lock across model calls |

**Defect found and fixed** (reproduced, now with a regression test):

- **Before:** a query that hit its deadline was treated like schema drift. It returned "could not be read. Check its
  structure", then ran a health re-check on the same SQLite connection, whose progress-handler deadline had already
  passed. That re-check could be interrupted too, and record working definitions as broken: a false `unhealthy`,
  readiness 503, and breakdowns wrongly left out of later answers.
- **Fix in `bi/sources.py`:** the snapshot gives the connection a fresh deadline when it closes (`_deadline`).
- **Fix in `bi/engine.py`:** `timed_out()` recognises SQLite's `interrupted` and Postgres's `QueryCanceled`. A
  timeout returns `TIMEOUT_ERROR` with `timed_out: true` and no rows. It isn't retried, and it doesn't re-check the
  model.

**Identity-bound audit** (actor, policy result, correlation ID): **not added**. The master prompt requires the
identity boundary first, and Phase 4 kept the app local with no identity. The Phase 2 audit-health signal stays.

**Tests:**

- `tests/test_reliability.py` (4 tests):
  - a query past its deadline gives an explicit timeout, no rows, no re-check, and a working connection afterwards
  - work after a long snapshot gets its own deadline (this test fails without the fix)
  - a database replaced by garbage gives `/api/ready` 503 and an explicit error with no rows, while liveness stays
    200
  - a local-model outage falls back to the rules, with a note and no model credited
- `tests/test_postgres.py`: `statement_timeout` is set, and a cancelled statement is recognised as a timeout.

**Results:**

| Check | Result |
|---|---|
| `python -m unittest discover -s tests` | `Ran 230 tests`, `OK` |
| `node tests/test_ui.cjs` | 25 checks passed |
| `ruff check bi tests` | Passed |
| `python -m bi.health` | Both models OK |

**Not covered:** network partitions to a remote PostgreSQL, a long soak run, and cancellation when a client
disconnects. The database stops the work at its deadline, but nothing stops it sooner when the browser goes away.
No queues, pools or services were added, because nothing measured shows a need.

**Exit gate (Phase 6): Pass**, for the local demo. The failure tests show explicit errors, bounded work, observable
health, and no success-shaped partial results.

## Phase 7: evaluation and regression program

**Prerequisites:** Phases 0 to 6 passed. The scenarios link to tests from those phases.

**Changes:**

- `docs/evaluation/scenarios.csv`: all 200 scenario IDs, in order, with these fields from the workbook's catalogue:
  category, title, exact input, dataset, priority and severity. Each scenario also has:
  - **gate:** accuracy, security, model, performance, reliability, regulatory or cross-cutting
  - **linked tests:** the regression tests that assert its expected behaviour on the frozen synthetic fixtures
  - **coverage:** `full`, `partial` or `none`
  - **gap:** a stated gap for every partial or unlinked scenario, for example "no live model run", "authorization
    part not testable: no identity boundary", or "needs DPO/legal review"

  77 scenarios are linked, chosen only where a test genuinely asserts the expectation. The rest are left unlinked
  rather than stretched to fit.
- `tests/evaluate_scenarios.py`: runs every linked test once and writes `docs/evaluation/scenario_results.csv` and
  `scenario_run.json`. The run file records the time, commit, uncommitted-changes flag, Python and platform,
  definition versions and each test's outcome. Status can only be as good as the evidence: a skip is Not Tested, a
  partial link is Partially tested, and a failure is Failed. Gates are summarised separately and failures are
  listed by priority; nothing is averaged. The script exits 1 if any scenario fails.

**Run (4 December 2026, Python 3.9.6, macOS, embedded PostgreSQL, uncommitted working tree):**

| Gate | Passed (code-level) | Partially tested | Not Tested |
|---|---|---|---|
| accuracy | 39 | 9 | 52 |
| security | 15 | 2 | 23 |
| reliability | 3 | 2 | 5 |
| model | 2 | 2 | 11 |
| performance | 1 | 2 | 12 |
| regulatory | 0 | 0 | 15 |
| cross-cutting | 0 | 0 | 5 |
| **Total** | **60** | **17** | **123** |

All 85 linked tests passed. No scenario failed, and none was skipped.

**Separation kept:**

- These are code-level synthetic results. The performance, live-model, regulatory and cross-cutting scenarios stay
  Not Tested, and their gaps say what real validation they need.
- Authorization scenarios (SC-126 to SC-130 and others) stay Not Tested, or Partial where routing alone was tested:
  there is no identity boundary.
- The workbook itself was **not** edited. Its actual fields stay blank and its status stays `Not Tested`, as the
  master prompt requires. `scenario_results.csv` is the evidence an assessment owner can copy in, scenario by
  scenario.

**Exit gate (Phase 7): Pass.** Executed scenarios have reproducible inputs (frozen synthetic fixtures, named
tests), independent expected results (oracles or explicit assertions), real recorded evidence, and traceability by
stable ID. Untested cases stay explicitly untested.

## Phase 8: performance and scale evidence

**Prerequisites:** Phases 0 to 7 passed.

No representative infrastructure, workload, concurrency target or owner-approved SLO was supplied (assumption
ASM-008). So this phase **constrains the supported scale** rather than claiming one. It adds a reproducible local
baseline, `tests/benchmark.py`: every sample question, one at a time, 5 runs.

| Dataset | Fact rows | Requests | Not OK | p50 | p95 | Max |
|---|---|---|---|---|---|---|
| delivery | 54,906 timesheets | 75 | 0 | 10.8 ms | 16.4 ms | 16.7 ms |
| superstore | 9,994 order lines | 60 | 0 | 5.7 ms | 14.9 ms | 15.2 ms |

These figures are from macOS arm64 with Python 3.9.6, in-process, with a single user and no model or network.
Treat them as a regression reference for this machine only.

**Supported envelope** (what the code enforces, not a measured capacity):

- one local user, on loopback only
- synthetic datasets of this order of size
- CSV imports of up to 100,000 rows
- 16 concurrent requests, then 503
- a 10-second statement deadline
- no result cache

The following are **not measured**:

- concurrency and soak behaviour
- high-cardinality and large-export behaviour
- remote PostgreSQL latency
- model latency and cost
- memory growth

**Exit gate (Phase 8): Pass, scale explicitly constrained.** No capacity, SLO or scale claim is made. Owner-approved
targets and representative infrastructure are needed before any such claim (owner: SRE / product).

## Phase 9: optional model and provider evaluation

**Prerequisites:** Phases 0 to 8 passed.

**Not applicable.** No provider endpoint, model version, contract, processing location or retention terms have been
supplied or approved. The only adapter is an OpenAI-compatible local one, tested against a fake server, and there is
no Anthropic adapter.

The model feature stays **off by default**: `BI_LOCAL_LLM_URL` is unset, and the SQL fallback is off (Phase 1).
When a model is configured, it is constrained to structured intent, validated through the governed path (Phase 5).
The deterministic rules stay the baseline and the fallback when the model is unavailable (Phase 6 test).

No model was evaluated and no quality claim is made. To change this, owners need to supply:

- the endpoint, exact model and version, region, retention and subprocessor terms (owners: AI platform, legal,
  procurement)
- approved quality, safety, latency and cost criteria

Paired, repeated trials can then run against the Phase 7 scenarios.

**Exit gate (Phase 9): Not Applicable.** The model feature stays disabled.

## Phase 10: governance and release decision

**Prerequisites:** Phases 0 to 9 recorded.

No release authority has approved any scope, and none of these exist yet:

- a DPO or legal assessment (GDPR roles, lawful basis, DPIA, AI Act role and classification)
- security, data-owner, provider or operational approvals
- a maintained risk register with owners

None of these can come from code. The workbook's risk register (sheet 12) and roadmap (sheet 13) remain the open
items, with their owners. This work changes the evidence behind REC-004, REC-005, REC-006 and REC-009: it shows
those recommendations implemented for the local demo. It does not close their acceptance criteria for a pilot.

**Exit gate (Phase 10): the platform remains a local, synthetic-data demo.** There is no approved scope change and no
claim of enterprise readiness, model quality, production capacity, or GDPR or EU AI Act compliance.

## Owner decision: language model when the rules can't answer (4 December 2026)

The owner directed: **"The tool should go to LLM if it cannot answer… it should be able to interpret natural
language in any case."** This revises the Phase 1 default.

**Trigger.** The question "How many people were underutilized last month? What's the reason, how can such
instances be avoided?" got a clarifying prompt with run-together words: "‘underutilized such instances avoided’".
Two causes:

- No local model was configured on the machine, so there was nothing to fall back to.
- The code only asked the model when the rules found *no* ambiguity, and this question raised one.

**Behaviour now, when a local model is configured** (`bi/engine.py` `_rules_cannot_answer`):

- If the rules have no confident reading, find words they can't apply, or find no measure, the question goes to the
  model.
- The model first produces a governed `SemanticQuery`, validated and compiled like any other answer (Phase 5).
- If the governed definitions can't express the question, the model drafts one guarded SELECT. That is now automatic.
  `BI_SQL_FALLBACK` defaults to `1`; `0` turns it off. The answer keeps `verified: false`, the Unverified label and
  the note on what its limits do and don't prove.
- The model's prompt now tells it never to drop part of a question. If a condition can't be expressed (for example
  a threshold per person), it must say so, which leads to a draft rather than a silent approximation.
- A genuine choice, such as which governed meaning of "performance", is still asked and never guessed, with the draft
  offered as one of the options. This also applies when nothing else matched (`_real_choice`).
- If the model is unavailable, the rules' answer or question stands, with a note.

**Behaviour without a model:** unchanged, except that the clarifying prompt now quotes each word it couldn't apply
separately.

**Tests:** `tests/test_fallback.py`:

- unreadable questions go to the model's governed reading, then to a draft
- the governed reading is used when it can express the question
- a model outage falls back to the rules
- real choices are still asked
- `BI_SQL_FALLBACK=0` stops every path to a draft

`tests/test_governed_path.py` covers the readable prompt without a model. Full suite: `Ran 233 tests`, `OK`; UI
checks 25, ruff passes.

**Residual risk** (as recorded in Phase 1): a drafted answer is not checked against the governed definitions. Its
database work is bounded by the 10-second deadline, not by a cost budget. It is labelled Unverified and limited to
the synthetic demo. No model is installed on this machine yet, and choosing one is the owner's decision.

### Follow-up: a real local model (4 December 2026)

The owner approved installing Ollama 0.40.21 and `llama3.1:8b` on this machine (Apple M5, 16 GB). Asking the
underutilization question through the engine against that model showed four problems the stand-in server could not:

| Seen with the real model | Change |
|---|---|
| Constrained decoding made the model fill in every array and field until it hit its 768-token limit (cut-off JSON, about 33 s) | The reading schema bounds every array (`maxItems`) and requires only `answerable`, `reason`, `metrics`, `dimensions` |
| Invented filters and wrong periods ("last quarter" as the last 90 days) | The rules work out the period (`parse_time`), give it to the model and keep it; the prompt has three short examples |
| "Underutilized" was read as plain utilization, so the threshold was silently dropped | The prompt names threshold words and says to decline them, so the question goes to a draft |
| Drafts that used a measure's label as a column; the corrected draft then hit the snapshot's deadline, already spent while waiting for the model | One correction: a blocked or failing draft goes back to the model once, with the error (and, for a measure used as a column, its expression), then through the same guard. Each drafted statement gets its own deadline (`sqlguard.execute`). The model wait is `BI_LOCAL_LLM_TIMEOUT` (default 30 s, was a fixed 15 s) |

The UI also showed 0.68 as "0.7" in drafted results, which hid that a value was below a 0.7 threshold. Drafted
columns now keep four significant digits.

**Manual result** (synthetic data, one machine, not a benchmark or a regression test): the question returns an
Unverified draft listing 25 people below 70% utilization in November 2026. That matches an independent count on the
same data, and the threshold the model chose is stated in its note. The "why" and "how to avoid" parts are not
answered by a draft. Readings took about 3–6 s and drafts about 8–16 s. In a manual run, "data folks … from banks"
lost its filters, so a small model can still misread a question: the answer shows its reading, and drafts stay
Unverified.

**Tests:** `tests/test_fallback.py` covers:

- the correction: once only, and re-checked
- the measure-as-column hint
- a slow model not spending the draft's deadline (fails without the `sqlguard` change)
- the period hint and its override
- the bounded schema and minimal readings

`tests/test_ui.cjs` covers draft precision. Full suite: `Ran 241 tests`, `OK`; UI checks 26, ruff passes.

### Follow-up: closed months stay put (4 December 2026)

**Cause of the drift.** The same question gave 27 people, then 25 later that day. The demo's live feed was the cause:

- once its late timesheets ran out, it moved half an hour to billable on two random rows from the last 7 days every 8 s, with no limit;
- the last 7 days reach back into a month that had already ended (November);
- the edits only ever added billable hours, so November utilization kept rising.

Neither the query nor the model was at fault.

**Change.** Owner decision: make closed months stable and label the open one.

- `governance.period_close: "month"` (Delivery model): months before the current one are closed.
- `bi/data.py`: late timesheets are generated and fed only for the open month. Corrections touch only the open month and stop after 200 per run (`MAX_CORRECTIONS`).
- `bi/engine.py`: results and why-answers whose period reaches the open month carry `period` and a note ("Includes December 2026, which is still open …"). For drafted queries the upper date bounds in the SQL are read. With no date bound or no upper bound, the note is added.
- The Superstore model has no close rule and isn't labelled.

**Evidence.**
- `tests/test_period_close.py` has 9 tests. The closed-month test fails when the open-month condition is removed.
- Manual check in the running app with the feed on: after the demo database was rebuilt, 290 feed updates left November identical row for row (27 people below 70%), while December moved. The drafted answer also returned 27 and was not labelled open.
- Full suite: `Ran 250 tests`, `OK`; UI checks 26, ruff passes.

**Not done:** an adjustments log for corrections to closed months, and a data version recorded with each answer and export. A real system would also need an agreed close date (a few working days after month end) rather than the first day of the next month.

### Follow-up: a conversation test (4 December 2026)

I ran an 11-question conversation in the app with `llama3.1:8b`, each question building on the last. 4 answers were wrong or misleading:

1. **Follow-ups the rules had read correctly were sent to the model, which lost the context.** "Only for directors" came back by grade with no filter, and "What about last quarter?" lost its top 5. The cause: a short follow-up scores low because inherited context doesn't count, and the routing rule added earlier today sent every low score to the model.
   - Fix: a follow-up the rules read in full (no unread words, nothing to ask) stays with them.
   - The same applies to the no-model refusal, so "Compare with the previous month" works without a model too.
2. **People within a group weren't understood**, by the rules or the model. Examples: "Which of them had the lowest utilization?" after filtering to directors, and "Show the 5 directors with the lowest utilization".
   - Fix: the rules rank the counted entity (consultants, or customers in Superstore) inside the filtered group. "N directors" uses that limit, and "which of them" refers to the groups on screen or, if there are none, the people in the filtered group.
   - "Who …" means the people, when a model has only one kind.
3. **A measure the data doesn't have was answered with another one.** "Employee satisfaction" came back as per-person utilization.
   - Fix: the draft names the measure the question asks for, and the prompt says to decline rather than substitute.
   - `bi/llm.unknown_measure` then refuses the draft when no column or governed definition matches that measure's words (counted things such as "employee" are set aside).
   - The check is coarse on purpose. It stops satisfaction, attrition, NPS and CSAT, and still allows "shipping delay" and "underutilized".

**Rerun in the app:**
- All 9 governed questions were read by the rules, at 13–28 ms each.
- "Which of them" listed the 11 directors, lowest first, and the top 5 was kept.
- The underutilized draft still returned 27.
- The satisfaction question was declined.

**Still open:** a question that isn't a follow-up and names no period uses all data. In the run, "Show the 5 directors with the lowest utilization" asked after a "last month" conversation answered over all data. The answer says so ("across all available data") and carries the open-month note.

**Tests:**
- `tests/test_follow_ups.py`: 5 conversation tests with the rules alone.
- `tests/test_fallback.py`: follow-ups make no model call, and an absent measure is refused while a derived one is allowed.
- Full suite: `Ran 257 tests`, `OK`; UI checks 26, ruff passes.

**Resolved later the same day: the conversation's period carries over.** A question that names no period now keeps
the period being discussed, with a note: "Same period as your previous question: Last month. Say 'all time' to use
all the data."

- **Not carried:** without a conversation, or when the question names its own period. A trend also picks its own span.
- **"Why":** a "why" question uses the period being discussed instead of asking.
- **"All time":** a new phrase that widens a question (or a follow-up) to all data. It also stops the model from
  inventing a date range. In the run, the model had made up an "All time" range and dropped the top 5.
- **Follow-up cue words** ("same", "but", "instead", "also", "then", "again", "too") are read as filler, so "Same,
  but all time" stays with the rules.
- **Checked in the app:** "Show the 5 directors with the lowest utilization" after a "last month" question listed
  last month's 5 directors (Rohan Nguyen at 40.3% first). "Same, but all time" kept the 5. The "why" that followed
  asked which periods to compare.
- **Tests:** 7 more. Full suite: `Ran 264 tests`, `OK`.

### Follow-up: database changes (4 December 2026)

I changed copies of the demo database nine ways underneath a running engine and asked the same four questions before
and after each change.

**Handled before this change:**
- **New rows** and **renamed values:** shown on the next answer.
- **Renamed column:** followed, with a note.
- **Dropped column or table:** that breakdown is left out and said so, and the source is marked unhealthy.
- **New column:** reported once.

**Two gaps, now fixed:**

1. **Changes that give wrong numbers without an error weren't noticed for up to 5 minutes.**
   - With `timesheets.revenue` stored as text, every revenue answer read $0.00. With one client repeated in `clients`, Banking revenue doubled. Health still read *healthy* in both cases.
   - The health check catches both, but for SQLite it only ran on the 300-second interval or after a failed query, because `Source.version()` always returned 0.
   - `SQLiteSource.version()` now changes with every committed write (the stat of the database file and its write-ahead log). So the check runs before the next answer after any write.
   - The check takes about 15 ms in the test database; in the live demo, an answer right after a feed write took about 100 ms instead of 10 ms.
   - The version is taken before the check, so a write during the check isn't missed.
   - PostgreSQL still relies on the interval.
2. **An emptied base table was healthy and gave blank answers.** The check now reports it as an error ("The base table timesheets is empty …"), so the source is unhealthy and `/api/ready` returns 503. An empty result from a source with no data says "this is not a real zero".

**Rerun:** all nine changes were caught before the next answer. Revenue stored as text is refused, and the industry breakdown is left out rather than doubled.

**Tests:** `tests/test_health.py` has 4 new tests and 1 updated. All of them fail without the fixes. Full suite: `Ran 268 tests`, `OK`.

**Still open:**
- PostgreSQL has no cheap write signal. Something like `pg_stat_database` or a change-log table would be needed.
- A renamed value ("Cloud" → "Cloud & Infra") is not flagged, so a saved filter on the old value now matches nothing.

### Follow-up: a leave tracker as a source (4 December 2026)

I uploaded a synthetic Excel leave tracker (216 bookings, 114 people, December 2026 to March 2027, with each person's
current project) and asked 12 questions, including follow-ups.

**Before this change, the answers went wrong in these ways:**
- Most questions went to the local model, because the draft model only knew the column headers. "leave days",
  "people", "projects" and "booked" were all unknown. The model then invented periods ("Today") or dropped filters.
- "January" meant January 2026, which is before the data starts.
- "annual" in "annual leave" was read as a yearly breakdown.
- "who" listed employee IDs.
- Only the start date was used, so a booking from 28 December to 8 January counted wholly in December. A question like "who is off on 24 December" couldn't be answered.
- Users saw validation messages such as "Pick at least one metric."
- Auto-routing sent leave questions to the Delivery source.

**Changes:**
1. **Bookings by day.**
   - A start/end date pair with the same stem is mirrored as one row per working day of each booking. A booking with only weekend days keeps one row.
   - The draft model reads that table. *Leave days* counts each person once per day, so overlapping bookings for the same person aren't counted twice: 968 days, against 1,012 booked days.
   - *Leave bookings* counts rows.
   - Numbers per booking are spread over the booking's days, so they still add up.
2. **Draft vocabulary.**
   - The subject comes from the file name ("leave"), which gives "leave days", "on leave" and "off".
   - Person ID counts get "people" and "headcount".
   - The last word of a label becomes a synonym ("projects"), but never for a Yes/No column.
   - "Who" groups by the name column, not the ID.
3. **Dates.**
   - A month or quarter named without a year falls in the data's own range.
   - New phrases: single days ("24 December"), "next week / month / quarter / N weeks", and a month on its own ("what about January?").
   - A trend with no period covers all the data when the data runs past today.
4. **Parser.**
   - A value name beats a grain word or a measure word ("annual leave").
   - A value shared by two columns is settled by the column named next to it ("no backfill arranged").
   - Filler words such as "booked" are ignored.
5. **Local model guard.**
   - A period the question never mentions is dropped.
   - A value the question names exactly is kept, with a note.
   - A reading that fails validation gets a plain refusal.
   - The SQL draft prompt for file sources no longer crashes: it read `source.columns` as a method.

**Rerun:**
- Of the 12 questions, 10 are now answered by the rules alone, with correct figures.
- Auto-routing picks the tracker for every leave question.
- Before the change, 9 went to the local model and 4 were wrong.

**Tests:** `tests/test_spans.py` has 21 tests. Full suite: `Ran 289 tests`, `OK`.

**Still open:**
- **Cross-source questions** need both the tracker and the timesheets: "people on leave in December who were underutilized last month", or "share of a project team's capacity lost to leave". Answering them needs a join between sources on a shared key, which is a separate design.
- **Public holidays** aren't known, so 1 January counts as a working day.
- **Rejected bookings** still count as leave. To exclude them, add a filter in the sidecar, or ask "approved leave".


### Design: questions that need two sources (4 December 2026)

Two questions from the leave-tracker work need two sources at once:

- "Which people on leave in December were underutilized last month?" needs leave days from the tracker (a file) and
  utilization from the Delivery timesheets (SQLite).
- "What share of the Granite Cloud Migration team's capacity is lost to leave in January?" needs the team from Delivery
  and leave days from the tracker.

Before this change, the router sent each of them to one source. That source's rules couldn't read the other half, so
the question went to the local model, which refused or answered wrongly.

**1. A shared key is declared, not guessed.**
- Links live in `semantic/links.json`, beside the semantic models. A link names two *sides* and how each side
  identifies a person:
  - **Delivery:** the model `professional_services`. It has no ID breakdown, so the link adds one,
    `consultant_id = t.employee_id`, for joins only. The parser never sees it, so a "5" in a question can't be read
    as consultant 5. The Delivery model's reviewed definitions don't change.
  - **Leave tracker:** any connected model with an `employee_id` breakdown and a `days` measure. An uploaded file's
    model is drafted, and its name comes from the file name, so the side is matched on structure.
- The two sides write the key differently: `E0012` in the tracker and `12` in Delivery. The link says how to compare
  them: `"normalize": "digits"` reads both as the number 12. Nothing else is inferred.
- Each side also names a person-name breakdown. When the key matches and the names don't, the answer says so.
- The link holds the demo definitions that the join answers need:
  - *Underutilized* means utilization below 70%.
  - *Capacity* means team members × working days (Monday to Friday) in the period.
  - *Team* means the consultants with timesheets on the project.
- A link has its own version and fingerprint, like a model, and a governance status. It is `demo` here.

**2. The join runs in the app, after one governed query per source.**
- Each side runs its own compiled, read-only query in its own snapshot, grouped by key and name. The query goes
  through the same validation and health checks as a single-source answer.
- The app joins the two results on the normalized key.
- This works for any pair of SQLite, file cache and PostgreSQL sources, because neither database needs to reach the
  other.
- **Alternatives considered:**
  - `ATTACH` the file cache to the Delivery SQLite connection. This only works when both sides are SQLite, and it
    would mean one hand-written SQL statement across two models' tables. The model compiler only knows one model.
  - Copy one side into the other's database. This writes to a source, and sources are read-only.
- **Bounds:** each side returns at most 1,000 people. If either side has more, the answer is refused rather than
  joined on a partial list. This is enough for the demo's 132 consultants. Filtering the second query by the first
  side's keys would remove the bound, but it needs the key converted back into the other side's form. That is a later
  step.

**3. The router detects a two-source question before it scores sources** (`router.linked`).
- For each link whose two sides are both connected, each side has *anchor* words:
  - the synonyms of the measures the link uses (leave days on one side, utilization and capacity on the other);
  - the words of the link's conditions ("underutilized", "on leave").
  - A word both sides know, such as "people", is not an anchor.
- A question with anchors from both sides is a two-source question. It is split where the second side's first anchor
  starts. Each side's own rules parser reads its own part for the period and filters. So "in December" belongs to the
  leave part, "last month" to the Delivery part, and "Granite Cloud Migration" to Delivery's project filter.
- **Two question shapes are supported:**
  - **people:** "which / who … X … Y". The answer lists the people on both sides who meet each side's condition.
  - **share:** "share / percentage / proportion … capacity … leave". The answer is the team's leave days divided by
    its capacity.
- Any other question with anchors from both sides gets a plain refusal. The refusal says which shapes work. The
  question is not passed to the local model, which can't join sources.
- Questions with anchors from one side only are routed exactly as before.
- Detection runs only in *Auto*. When the user has picked one source, the question stays with that source.

**4. Answers stay labelled and governed.**
- The answer type is `linked`. It names both sources, the link, its version and the key.
- Status is the weaker of the two models and the link. The tracker is a draft, so the answer is labelled as one.
- Every definition the answer used is in its notes: the threshold, the capacity rule, and the reference month for the
  team.
- The notes also list the people left out because the key matched on one side only, and names that differ between
  the sources.
- The open-month note applies to the Delivery part, as it does in a single-source answer.
- "Show steps" lists both compiled statements, with no model-written SQL.
- The question log records the answer under the link's ID.
- A broken definition on either side refuses the answer, the same way a single source does.
- Follow-ups and drill-down are not offered on a joined answer yet, because there is no single query to build on.

**Smallest version built:** the one link above, the two shapes and the rules parser only. **Not built:** links
between other models, a joined trend over time, follow-ups on a joined answer, or the local model reading a
two-source question.

**Rerun** against the synthetic tracker (216 bookings) and the demo database, with today set to 4 December 2026:
- **People question:** 13 of the 68 people on leave in December had utilization below 70% in November. Each name is
  listed with both figures.
- **Share question:** leave takes 6.9% of the Granite Cloud Migration team's capacity in January 2027. That is 26 of
  378 person-days: 18 people with November timesheets × 21 working days. The answer notes that the team comes from
  November, and that 47 other people with January leave are not on the team.
- Both are answered by the rules alone. "Utilization and leave by month" is refused, with the two supported shapes
  as examples.

**Tests:** `tests/test_cross_source.py` has 17 tests. Expected figures are computed straight from the demo database.
The tests cover the two example questions, people left out on either side, names that differ, the status and
labels, the question log, a broken definition, the refusal (the local model is never asked), routing for one-source
and two-source questions, and link validation. Full suite: `Ran 306 tests`, `OK`. `ruff check .` is clean.

### Follow-up: relative dates on old data (8 December 2026)

After "Monthly sales trend in 2021", the follow-up "What was the reason for increase in sales in the last few months"
came back Unverified and empty: "last few months" wasn't read, the model's query counted from today (2026) while the
data ends in December 2021, and a single query can't explain a change.

**Changes:**
- "Few" and "several" mean 3, "couple" means 2. After a question about an earlier period they count back from that
  period's end, with a note saying so.
- "Last month", "last 3 months", "last quarter" and trends with no period count back from the end of the data when
  the usual period starts after it. The label says "the latest in the data". "This month" and "today" still mean now.
- A month named without a year is found in old data ("November" is November 2021).
- "Why" questions never go to model-written SQL, and the "let the model try" option isn't offered for them.
- A drafted query that finds nothing says so and gives the dates the source covers.
- The local model is told what dates the data covers.

**Tests:** `tests/test_relative_dates.py` (8 tests); one expectation in `tests/test_fallback.py` changed on purpose.
Full suite: `Ran 314 tests`, `OK`.

