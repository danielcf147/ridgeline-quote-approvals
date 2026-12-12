# Ridgeline Quote Approvals

A Python FastAPI + SQLite service that takes the extraction team's draft quotes, prices them from the read-only reporting export, checks stock, flags what a quote specialist must look at, and routes each quote to the right approver under Ridgeline's approval policy. Every sign-off, approval, rejection and denied attempt is audited. The service never writes to SAP or to the reporting database.

## Repository

https://github.com/danielcf147/ridgeline-quote-approvals

```
app/                      service code
  config.py               settings from env vars + config/approval_rules.json
  clock.py                "now" from PROCESSING_TIME (never the system clock)
  reporting.py            read-only loader for data/reporting_db
  pricing.py              contract/list pricing, Decimal money, effective discount
  stock.py                stock API client: timeout, retries, backoff, retry_after
  routing.py              specialist flags, approval tier, backup approver, duplicates
  workflow.py             who may sign off / approve / reject, from which status
  db.py                   SQLite: quotes, approvals, audit_log
  main.py                 FastAPI endpoints
config/approval_rules.json  approval policy (thresholds, roles, limits)
scripts/process_drafts.py   batch run -> outputs/routing_results.json
scripts/reliability_demo.py reliability scenarios -> outputs/reliability_report.md
tests/                    pytest (rules, boundaries, retries, API roles, audit)
data/                     challenge data pack (read-only input)
outputs/                  generated results
```

## How to Run

Windows, Python 3.10+ (tested on 3.13), from a Command Prompt.

**1. Set up**

```bat
git clone https://github.com/danielcf147/ridgeline-quote-approvals.git
cd ridgeline-quote-approvals
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

**2. Start the mock stock API** (in a second Command Prompt, leave it running)

```bat
cd ridgeline-quote-approvals
.venv\Scripts\activate
set MOCK_FAILURE_RATE=0.1
python data\mock_stock_api.py
```

**3. Process the sample drafts**

```bat
python scripts\process_drafts.py
type outputs\routing_results.json
```

Retries against the mock are logged to the console. Results are written to `outputs\routing_results.json`.

**4. Run the API**

```bat
uvicorn app.main:app --port 8000
```

On first start the database (`quotes.db`, or `DB_PATH`) is empty, so the service processes `data\draft_quotes.json` to seed it. Interactive docs: http://localhost:8000/docs. Example flow for DQ-24106 (routed to U04 because U02 is out of office):

```bat
curl http://localhost:8000/quotes
curl -X POST -H "X-User-Id: S02" http://localhost:8000/quotes/DQ-24106/signoff
curl -X POST -H "X-User-Id: U02" http://localhost:8000/quotes/DQ-24106/approve
curl -X POST -H "X-User-Id: U04" http://localhost:8000/quotes/DQ-24106/approve
curl "http://localhost:8000/audit?quote_id=DQ-24106"
```

The U02 call returns 403 and is recorded in the audit log. To start over, stop uvicorn and run `del quotes.db`.

**5. Tests and reliability demo**

```bat
pytest -q
pytest tests\test_approval_rules.py -v
python scripts\reliability_demo.py
```

The demo starts and stops its own mock on a free port, so step 2 is not needed for it.

**Configuration.** `.env.example` lists the variables. The service reads them from the process environment, so set them in the shell before running (for example `set PROCESSING_TIME=2026-10-12T15:00:00-05:00`).

| Variable | Default | Purpose |
|---|---|---|
| `STOCK_API_URL` | `http://localhost:8080` | Stock API base URL |
| `PROCESSING_TIME` | `2026-10-12T09:30:00-05:00` | The service's "now"; the system clock is never used for business dates |
| `DB_PATH` | `quotes.db` | SQLite file for the API |

## Approach

**Pipeline.** Each draft goes through the same steps, in file order:

1. **Duplicate check.** Same `rfq_id` and the same set of (part, quantity, unit) as a draft created up to 24 hours earlier means `status: duplicate`, `duplicate_of` the original, no stock call and no approval request.
2. **Pricing** (`Decimal` throughout). Contract price if `valid_from <= today <= valid_to`, otherwise list price, with expired contracts flagged. The proposed discount is applied on top. Each line net is rounded to cents (half-up), then summed. Effective discount = 1 - net total / list total.
3. **Stock.** One batch call per draft. Lines that are out of stock everywhere, not found, or have readings older than 24 hours are flagged.
4. **Specialist flags.** Extraction confidence below 0.85, the stock findings above, an expired contract, a reporting export older than 36 hours, and stock unavailable after retries. Line-level flags come first, then quote-level ones (`line: null`).
5. **Routing.** Tiers are evaluated highest first from `config/approval_rules.json`. Over 25% goes to the VP. Over 15%, or a net total of $25,000 or more, goes to the regional manager of the customer's region. Everything else is `specialist_only`. If the approver is out of office today, the `backup_approver_id` chain is followed (up to 3 hops).

**Workflow (API).** `pending_signoff`, then a quote specialist signs off. After that it is `approved` if specialist_only, otherwise `pending_approval`, and then only the routed approver (backup already applied) can approve or reject. Duplicates accept no actions. A wrong role, wrong user or wrong status gets 403, and the attempt is written to `audit_log` with who, action, when, status before/after and the reason.

**How I resolved ambiguities in the policy:**
- Boundaries are compared on the unrounded value. Exactly 15% (under $25k) is specialist_only. Exactly 25% and exactly $25,000 go to the regional manager.
- Overlapping tiers go to the highest, so over 25% means the VP at any total.
- Contract prices count toward the effective discount. That's why DQ-24103 (22% proposed) reaches the VP and DQ-24107 (12% proposed) reaches the regional manager.
- Flags don't change the approval tier. The specialist reviews flagged lines before routing either way.
- A part missing from the stock API is flagged and still priced. Partial stock (some, but less than the quantity) is not in the policy and is not flagged.
- Any quote specialist may sign off, including the preparer. `block_self_signoff` in the config can forbid that.
- Out-of-office dates are inclusive, using the date in PROCESSING_TIME's offset.

**Results for the sample** (`outputs/routing_results.json`):

| Draft | Status | Net total | Eff. discount | Approver | Flags |
|---|---|---|---|---|---|
| DQ-24101 | specialist_only | 435.23 | 8.00% | | |
| DQ-24102 | approver_required | 132.46 | 18.00% | U01 | |
| DQ-24103 | approver_required | 728.80 | 26.22% | U05 | line 3 not found in stock API |
| DQ-24104 | approver_required | 2,191.00 | 30.00% | U05 | line 1 stock reading 49.5h old |
| DQ-24105 | specialist_only | 471.20 | 5.00% | | line 3 confidence 0.62 |
| DQ-24106 | approver_required | 47,652.00 | 5.00% | U04 (backup for U02) | |
| DQ-24107 | approver_required | 456.54 | 15.38% | U01 | line 1 contract expired |
| DQ-24108 | specialist_only | 1,517.40 | 10.00% | | line 1 out of stock everywhere |
| DQ-24109 | approver_required | 1,409.86 | 18.36% | U04 (backup for U02) | line 3 confidence 0.79, line 6 stock 49.5h old |
| DQ-24110 | duplicate | | | | duplicate of DQ-24102 |

## Reliability

- **Stock API client** (`app/stock.py`, standard library only): 2s timeout and 3 retries (4 attempts) on 5xx, timeouts and connection errors. Backoff is 0.5s, 1s, 2s, or the server's `retry_after_seconds` if longer, capped at 5s. 4xx is never retried. Every retry is logged. When retries run out, the client returns "unavailable" instead of raising, so the draft is priced and routed anyway and gets the flag `stock unavailable after retries`.
- **Stale data is flagged, not trusted.** That covers stock readings older than 24 hours and a reporting export older than 36 hours.
- **Deterministic time.** All business dates come from `PROCESSING_TIME`, so runs are reproducible and testable.
- **Read-only inputs.** The reporting export is only ever opened for reading. Nothing writes to SAP.
- **Atomic state changes.** A status change, its approval record and its audit entry are written in one SQLite transaction, guarded on the expected current status.
- **Tests.** `pytest -q` runs 29 tests: every tier, the 15%, 25% and $25,000 boundaries, backup and backup chain, duplicates, retries exhausted, retry_after cap, no retry on 4xx, API roles and the audit trail.
- **Reliability demo.** `scripts/reliability_demo.py` runs each scenario against a real mock subprocess and writes [outputs/reliability_report.md](outputs/reliability_report.md). The last run passed 5/5:
  - 10% failures: retries logged, all drafts got stock data.
  - 100% failures: 4 attempts per lookup, 9 drafts flagged, nothing raised.
  - PROCESSING_TIME 15:00: export is 37h old, so 9 drafts were flagged (0 at 09:30).
  - DQ-24110 marked as a duplicate of DQ-24102, with one stock lookup.
  - Roles: 4 denied attempts got 403 and were audited. The specialist signoff and the routed approver's approval returned 200.

## Production

```mermaid
flowchart LR
    EXT[Extraction service] -->|draft quotes| API
    SAP[(SAP)] -->|nightly export| RDB[(Reporting DB read replica)]
    RDB -->|read-only| API
    STOCK[Stock API] -->|read-only, retries + circuit breaker| API
    RULES[Approval rules<br/>versioned config] --> API
    UI[Specialist / approver UI<br/>SSO] -->|signoff, approve, reject| API
    API[Quote approvals service<br/>FastAPI, 2+ instances]
    API --> DB[(Postgres<br/>quotes, approvals, audit_log)]
    API -->|notify| MSG[Email / Teams]
    API -->|metrics, logs, traces| MON[Monitoring + alerts]
    API -->|approved quote| SEND[Sales sends quote<br/>SAP updated by existing process]
```

- **Deployment without writing to SAP.** The service runs as a container (two or more instances behind a load balancer) with Postgres instead of SQLite. It reads SAP data only through the reporting replica, using a read-only database user, so writing is impossible by credentials, not just by code. Approved quotes go to the sales team's existing send process, and SAP is updated the way it is today. Identity comes from SSO (OIDC) instead of the `X-User-Id` header, with roles mapped from the approvers table.
- **Monitoring.** Metrics: time from draft to approval (p50/p90, by tier and region), time waiting at each step (signoff, manager, VP), quotes by status and tier, flag rate by reason, duplicate rate, stock API retry/exhaustion rate and latency, export age, and 403 counts. Alerts fire on stock API exhaustion spikes, an export older than 36h, and quotes stuck in `pending_approval` past an SLA. Structured logs carry `draft_id` for tracing.
- **Changing rules without a code release.** Thresholds, roles, confidence and staleness limits already live in `config/approval_rules.json`. In production they move to a versioned rules table edited through an admin screen, with schema validation, four-eyes approval of rule changes, an effective-from date, and the rule version stored on every quote so past decisions stay explainable. Approver absences and backups come from the HR or approvers source, not code.
- **Two more weeks.**
  - Week 1: Postgres and migrations, SSO/OIDC auth, an edit-price endpoint with before/after values in the audit log (policy rules 2 and 12), and notifications to the next approver.
  - Week 2: a circuit breaker and short-TTL cache for the stock API, idempotent ingestion keyed by draft ID, SLA escalation when an approver doesn't act, a small specialist/approver UI, the metrics dashboard, load tests, and a CI pipeline running pytest and the reliability demo.
