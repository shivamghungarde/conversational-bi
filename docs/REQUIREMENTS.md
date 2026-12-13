# Conversational BI: internal pilot requirements

Draft v0.1, 8 December 2026. Target: pilot ready within 4 weeks (by 5 January 2027).

**Sources:** `Chat` = answers from the product owner in chat. `README`, `LOG` (PLATFORM_IMPROVEMENT.md), `ARCH`, `QC` (QC_IMPLEMENTATION.md), `BP` (BEST_PRACTICES.md), `Code`. `Proposed` = suggested here and not yet approved. All priorities are `Proposed`. "Existing" means the docs or code describe it; it was not re-tested for this document.

## 1. Objective and success measures

Pilot the current web app with team managers and analysts, on fabricated data, to answer utilisation, leave, budget and revenue questions in plain English.

| Measure | Target | Source |
|---|---|---|
| Answer accuracy on an agreed set of manager questions | At least 90% correct, none silently wrong | Chat |
| Time saved against building the answer by hand | Not set (OQ-03) | Chat |
| Regular use | Not set (OQ-03) | Chat |

## 2. Users

| Role | Need | Source |
|---|---|---|
| Team manager | Utilisation, leave, budget and revenue answers without building reports | Chat |
| Analyst | Same, plus uploading CSV/Excel and checking the SQL and definitions | Chat; README |
| Product owner | Setup, metric definitions, pilot evaluation | Proposed |

## 3. Scope

- **In:** standalone web app, run locally by each user; fabricated data only; better question understanding; more analysis; UI/UX polish; firm-approved cloud model once approved.
- **Out:** real or masked-real employee or financial data; shared server, login and access control; Power BI or Copilot integration.
- **Later:** real data (needs SSO, access control, DPO/legal review; ARCH), SQL Server source (not requested).

"Masked or mock first" is read as **fabricated records only**, because ARCH states that renaming employees in a real export is not sufficient.

## 4. Functional requirements

| ID | Requirement and user story | Acceptance criteria | Priority | Source |
|---|---|---|---|---|
| REQ-01 | Answer utilisation and timesheet questions. As a manager, I ask in plain English and get a figure, chart and table. | Questions in the agreed set match independently computed totals. | Must | Chat; README (existing) |
| REQ-02 | Answer leave questions. As a manager, I ask who is off and when. | Leave days count each person once per day; pending/rejected handling follows OQ-07. | Must | Chat; LOG (existing) |
| REQ-03 | Answer revenue, cost and margin questions. | Figures match independent totals for the agreed set. | Must | Chat; Code (existing) |
| REQ-04 | Answer budget questions (for example actual against budget). No budget measure exists today. | A budget source and definitions are agreed (OQ-01), and variance matches an independent calculation. | Must | Chat; Code |
| REQ-05 | Accept a CSV or Excel upload and answer questions on it. | The synthetic declaration is required; the draft model is labelled draft. | Should | Chat; README (existing) |
| REQ-06 | Use a firm-approved cloud model when the rules cannot read a question. | Works with the approved endpoint and its authentication; reading is validated through the governed query path; the rules still work if the model is off or down. | Must | Chat |
| REQ-07 | Never answer silently wrong. As a manager, I can tell whether an answer is governed, draft or Unverified. | In the agreed set, every answer is correct, asks a question, declines, or is clearly marked Unverified with its SQL. Whether Unverified wrong answers count as silent is OQ-04. | Must | Chat; README |
| REQ-08 | Keep context across follow-ups. | Follow-up chains in the agreed set keep filters, period and top-N. | Must | Chat; LOG (existing, to be measured) |
| REQ-09 | Maintain an evaluation set of manager questions with expected results, and report accuracy. | One command gives the pass rate for rules only and with the model, listing each failure. | Must | Chat; Proposed (BP) |
| REQ-10 | Answer more questions across timesheets and leave. Today only "which people" and "share of capacity" shapes work. | Each new shape agreed in OQ-02 passes against independent totals. | Should | Chat; LOG |
| REQ-11 | Add the further analysis agreed in OQ-02 (candidates: joined trends, follow-ups on joined answers, forecasting). | Defined once OQ-02 is answered. | Could | Chat; Proposed |
| REQ-12 | Improve UI/UX for managers and analysts. | Findings from a `ui-ux-improver` review rated Critical are fixed; Major ones are fixed or accepted by the owner. | Should | Chat; Proposed |
| REQ-13 | Let a user mark an answer right or wrong, and export that feedback. | Feedback is stored locally and can be collected from each pilot user. | Should | Proposed (BP) |
| REQ-14 | Record local usage counts so regular use can be measured. | Counts per day can be exported without question text by default. | Should | Proposed |
| REQ-15 | Let a pilot user install and start the app on their own laptop. | A user follows written steps on a clean pilot laptop and gets a first answer (OS: OQ-05). | Must | Chat; Proposed |

## 5. Non-functional requirements

| ID | Requirement | Acceptance criteria | Priority | Source |
|---|---|---|---|---|
| NFR-01 | Fabricated data only. | Non-synthetic classification is refused; pilot users are told the declaration does not inspect content. | Must | Chat; README |
| NFR-02 | Send only questions and field names to the cloud model, never data rows. | A test inspects the outgoing request. The current prompt also includes dimension values, which can include people's names (OQ-06). | Must | Chat; Code |
| NFR-03 | Cloud model use is approved before it is switched on. | Written approval names the model, region and retention terms. | Must | Chat; LOG Phase 9 |
| NFR-04 | Credentials for the model are never stored in code or logs. | Repository and log check finds none. | Must | Proposed (BP) |
| NFR-05 | App stays local only. | Non-loopback binding stays refused. | Must | Chat; LOG Phase 4 |
| NFR-06 | Audit trail: answers show source, time, definitions and SQL. | Existing checks keep passing. | Must | README (existing) |
| NFR-07 | Existing quality gates stay green. | Backend tests, UI checks, lint and model health pass. | Must | README |
| NFR-08 | Response time. Observed model times were 3-16 s on a local model; no target is agreed. | Target set in OQ-03. | Should | LOG |
| NFR-09 | Keyboard use and contrast on main screens. | No Critical accessibility finding open. | Should | Proposed (QC notes the audit is incomplete) |

## 6. Platform functions

| Module | Function | IDs |
|---|---|---|
| Question understanding | Rules, cloud model, follow-ups, clarifications | REQ-06, 07, 08 |
| Data sources | Timesheets, leave, budget/revenue, uploads | REQ-01 to 05 |
| Analysis | Why-analysis (existing), cross-source, further analysis | REQ-10, 11 |
| Interface | Answers, charts, UI improvements, feedback | REQ-12, 13 |
| Evaluation and operations | Question set, usage counts, install | REQ-09, 14, 15 |

## 7. Data inputs and outputs

- **Inputs:** fabricated timesheets (SQLite demo), leave tracker (Excel/CSV), revenue and cost (demo model), budget (not defined), user uploads.
- **Outputs:** answer text, chart, table, CSV export with trust details, feedback and usage export (proposed).

## 8. Assumptions, dependencies, risks, open questions

**Assumptions:** one user per installation; the product owner supplies the manager questions.

**Dependencies:** cloud model approval and endpoint access; budget definitions; pilot users' permission to install Python on their laptops.

**Risks**
- Four weeks is tight for this scope, especially model approval. Proposed fallback: pilot with rules (and no cloud model) if approval is late.
- The code refuses model endpoints outside a private network and the docs state an on-premises principle. A cloud model is a deliberate design change.
- ARCH still says network binding needs an opt-in, but LOG Phase 4 says it is now refused. This document follows LOG; ARCH needs updating.

| ID | Open question | Owner |
|---|---|---|
| OQ-01 | What is the budget data: file or system, level (project, client, practice), period and fields? | Product owner |
| OQ-02 | Which "more analysis" matters: cross-source shapes, joined trends, forecasting, something else? | Product owner |
| OQ-03 | Targets for time saved, regular use (and number of pilot users) and response time? | Product owner |
| OQ-04 | Does a wrong answer marked Unverified count as "silently wrong"? Proposed: no, but it counts against the 90%. | Product owner |
| OQ-05 | Which operating system are pilot laptops? Windows is outside the tested setup (LOG F-008). | Product owner |
| OQ-06 | May fabricated dimension values (names, clients) be sent to the cloud model? If not, can accuracy be held without them? | Product owner |
| OQ-07 | Should rejected or pending leave be excluded by default? | Product owner |
| OQ-08 | Which cloud model, and who approves it? | Product owner |
| OQ-09 | The list of manager questions for the 90% test: who writes it, and how many? | Product owner |
