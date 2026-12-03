# Best practices for building this as a standalone product

Current release scope: **local synthetic-data demo**. The implemented design is recorded in [ARCHITECTURE.md](ARCHITECTURE.md). The production controls below are a roadmap, not a requirement to add enterprise infrastructure to this demo.

## 1. Repository and project hygiene

- **Its own repository (done).** This project was split out of the personal-site repo with its history
  intact (`git subtree split`). Keep it independent: no shared code with other projects.
- **Keep it self-contained:** its own README, tests, run script and dependency file.
- **Use trunk-based development** with short feature branches, PRs and CI that runs the tests and a linter (ruff)
  on every push.
- **Version the semantic model like code.** Changes to metric definitions go through PR review, because a changed
  `revenue` definition changes every answer.

## 2. The semantic layer is the product

- **Govern metrics in one place.** Every metric has one owner, one SQL definition, a description, a format and
  synonyms. The NL layer never invents logic.
- **Mark metrics additive or not.** Shares of total and summed totals only make sense for additive metrics
  (revenue yes, margin % no). The narrator already respects this flag.
- **Link count metrics to what they count.** A distinct count such as customer count sets `"counts": "customer"`.
  Then "orders and customers by region" and "customers by region" count customers, while "top 5 customers" and
  "sales by customer" still break down by customer.
- **Check the model against the database, not just the code.** `python -m bi.health` (also run at startup)
  catches renamed columns, lookup keys that stopped being unique (silent double-counting) and schema changes.
  Run it nightly against each real source and before every model change ships.
- **Give the agent a stable contract.** Point it at views the database team owns (e.g. `bi.timesheets`), so renames
  are absorbed in the view. For planned renames, list the new name in `column_aliases` before the change ships.
  The agent can follow an unplanned rename it recognises, but a view or a declared alias never has to guess.
- **Add synonyms from real usage.** Review privacy-safe metrics in `data/synthetic/query_log.jsonl`. Question text is off by default; collect curated mock questions separately with expected interpretations.
- **When you outgrow JSON, adopt a standard.** dbt Semantic Layer (MetricFlow), Cube or LookML each give you
  metrics, joins, caching and access control. Keep `SemanticQuery` as the internal contract and write an adapter
  so the NL and UI layers don't change.

## 3. Natural language: on-prem, fast, honest

- **Keep questions on the network.** The rules engine needs no model at all. If you add one, self-host it
  (Ollama or vLLM on an internal GPU box) and keep the private-network guard in `bi/llm.py`. Log only locally.
- **Never let a model write raw SQL against the warehouse.** Have it fill a structured query constrained by
  JSON-schema enums, then validate and compile it yourself.
- **Use tiered interpretation for speed:** rules first (under a millisecond), the local model only when
  confidence is low.
- **Ask, don't guess.** Clarify vague measures, values that match several things, vague periods, and "why"
  questions with no period. Grow the `ambiguous_terms` list in the model from the question log.
- **Always show the interpretation** as chips, keep the SQL one click away, and stamp every answer with its
  "as of" time.
- **Template numbers, don't generate them.** If a local model later writes richer narratives, give it the computed
  result and check that every number it outputs appears in that result.

## 3a. "Why" questions

- Agree the **decomposition** with Finance and Delivery up front. Rate versus mix for utilization is standard, but
  leaders must recognise it. Show "Rate effect" and "Mix effect" in the table and tooltips, as the POC does.
- Choose `explain_by` dimensions per metric so explanations identify useful contributors rather than restating the metric. Decomposition alone does not establish causation.
- Watch out for **partial periods**: compare month-to-date with the same days of last month, never with a full month.
  The POC does this automatically.

## 4. Data access and real-time freshness

- **Query the system of record live**, through a read-only account with a statement timeout and the compiler's row
  caps. For real-time numbers, don't add a result cache. If load grows, cache for a few seconds at most, keyed on
  the data's last-change time.
- **Show freshness everywhere:** when the data last changed (`freshness_sql` in the model, e.g. the latest timesheet
  submission) and when each answer was computed.
- **Files:** set `BI_SOURCE_CLASSIFICATION=synthetic` and point `BI_SOURCE` at a mock file that an export job overwrites. The app reloads it when it changes.
- **Later:** pre-aggregate hot paths (daily utilization by practice and region) with incremental refresh once the fact
  table is large. Add row-level security in the compiler from the user's identity.

## 5. Quality: evals before features

- **Build a golden set.** Turn real questions plus the expected `SemanticQuery` into tests (`tests/test_engine.py`
  shows the pattern). Run it in CI, and measure the parser and the LLM path separately.
- **Track metrics:** interpretation accuracy, the share of questions answered without the LLM, p50/p95 latency,
  "couldn't answer" rate and thumbs-down rate.
- **Add a thumbs up/down control on each answer** and log it next to the query. That gives you an eval set for free.

## 6. Security and operations

- Put secrets (warehouse credentials) in a secret manager or environment variables. Never commit them.
  `.env` files are git-ignored.
- Add SSO (OIDC) before anyone outside your team uses it. Log who asked what.
- Containerise (one `Dockerfile`, health check at `/api/health`) and deploy behind a reverse proxy with TLS.
- Treat question logs as potentially sensitive business data: set a retention policy.

## 7. Suggested roadmap

| Phase | Scope |
|---|---|
| **0 (this POC)** | Synthetic data only, FastAPI/Pydantic modular monolith, existing UI, governed SQL, mock live feed and optional on-prem model |
| **1. Real data** | Connect the real timesheet/finance database, agree metric definitions, SSO and row-level security |
| **2. Trust** | Feedback buttons, golden-set CI, metric glossary pages, a self-hosted LLM for unusual phrasings |
| **3. Reach** | Slack/Teams bot over the same `/api/ask`, scheduled digests, saved/pinned questions |
| **4. Insight** | "Why did revenue drop?" driver analysis, anomaly alerts, forecasts |
