# MusicDesk

The digital desk of a private music teacher: students, a weekly timetable with
overlap protection, attendance, makeup credits and monthly charges.

![CI](https://img.shields.io/badge/CI-pytest%20%7C%20ruff%20%7C%20bandit%20%7C%20docker-blue)
![Tests](https://img.shields.io/badge/tests-24%20passed-brightgreen)
![License](https://img.shields.io/badge/license-MIT-green)

![MusicDesk dashboard with simulated demo data](docs/screenshots/dashboard.png)

![MusicDesk monthly charges with simulated demo data](docs/screenshots/charges.png)

> **Honesty note.** MusicDesk is an MVP for one teacher (one user = one
> organisation). It has no customers and no production deployment. The demo
> seed creates simulated, invented data, labelled `Demo data` in the UI. Performance
> numbers below are measured locally with the included benchmark — a
> regression yardstick, not a production capacity claim. Before real student
> data (which may include minors) it needs HTTPS, backups, an audit log, a
> GDPR review and database migrations (Alembic).

## Run it

Python 3.12+. Windows PowerShell, one command per line:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
python scripts\seed_demo.py
uvicorn app.main:app --port 8000
```

Open http://localhost:8000 and sign in with the simulated demo account
`demo@musicdesk.example` / `demo-password-123`, or create a fresh account.
Interactive API docs live at `/docs`; write requests need the `X-CSRF: 1`
header (the UI sends it).

macOS/Linux: same flow with `source .venv/bin/activate` and forward slashes.

PostgreSQL via Docker Compose:

```powershell
Copy-Item .env.example .env
notepad .env
docker compose up --build
```

Set a real `DB_PASSWORD` in `.env` first; set `COOKIE_SECURE=true` only
behind HTTPS.

Tests, lint and benchmark:

```powershell
python -m pytest -q
ruff check app tests scripts
python scripts\benchmark.py
```

Scalability foundations (v0.4.0) — worker, load test and metrics, each in
its own terminal while the server runs:

```powershell
python -m app.worker --once
python scripts\load_test.py --concurrency 20 --requests 1000
Invoke-RestMethod http://localhost:8000/readyz
Invoke-WebRequest http://localhost:8000/metrics
```

The worker drains the transactional outbox to a labelled local file sink
(`outbox-sink.log`; no email is sent). `/healthz` is liveness (process
only), `/readyz` is readiness (database reachable, 503 otherwise), and
`/metrics` is Prometheus exposition — scrape it from localhost or a
private network only, never expose it publicly. Money writes
(`POST /charges`, `POST /charges/{id}/payments`) accept an
`Idempotency-Key` header: retrying with the same key replays the original
response instead of duplicating the charge/payment. The full scaling
story — bottlenecks in order, trigger-based next steps, failure modes —
is in [docs/SCALING.md](docs/SCALING.md).

## Performance (measured, reproducible)

`scripts/benchmark.py` seeds a throwaway SQLite database — 200 students,
2,400 lessons, 2,400 charges, 1,200 payments — warms up, then times 30
in-process requests per endpoint (p50/p95). Single machine, sequential
requests, no network. v0.1 → v0.2 on the same seed:

| Endpoint | v0.1 p50 | v0.2 p50 | What changed |
|---|---:|---:|---|
| `GET /charges` (all 2,400) | 485.81 ms | 66.49 ms (3 pages) | N+1 removed: one `LEFT JOIN … GROUP BY` aggregate per page instead of one query per charge |
| `GET /finance/summary` | 64.27 ms | 4.26 ms | Two scalar-subquery aggregates in one round trip instead of one query per charge |
| `POST /lessons` (52-week series) | 88.37 ms | 10.96 ms | Validate once, lock once, one conflict range query, bulk insert |
| `GET /students` | 6.83 ms | 6.83 ms | Already indexed; unchanged |
| `GET /lessons` | 8.57 ms | 8.02 ms | Composite `(org_id, starts_at)` index |

Load test (`scripts/load_test.py`, stdlib only; read mix of charges,
students, lessons, summary and health against the demo seed, 1,000
requests, one uvicorn worker, SQLite, loopback on a shared 1.5-CPU
sandbox — a saturation finder, not production capacity):

| Concurrency | Throughput | p50 | p95 | p99 | Errors |
|---:|---:|---:|---:|---:|---:|
| 20 (two runs) | 287–412 req/s | 47–57 ms | 78–150 ms | 91–190 ms | 0 |
| 50 | 162 req/s | 298 ms | 413 ms | 482 ms | 0 |

Past ~20 concurrent clients the single worker + SQLite queues instead of
scaling — latency climbs, errors stay at zero. That measured knee is
bottleneck #1 in [docs/SCALING.md](docs/SCALING.md), and the reason the
next step is stateless instances + PostgreSQL, not a queue or Kubernetes.

Supporting changes: composite indexes matching the real query shapes
(agenda window, open credits, charges by period/due date, payments by
charge), SQLite WAL + `busy_timeout`, pagination with a hard cap
(`limit` ≤ 1000) on every list, gzip for larger responses, cache headers
(`no-store` on the API, one hour on static assets) and an
`X-Response-Time-ms` header on every response.

## Architecture

A deliberate monolith: FastAPI serves the JSON API and a dependency-free
HTML/CSS/JS interface. No build step, no frontend framework — for one
teacher's desk, that is the honest size. The scalability work is in the
foundations that are painful to retrofit — stateless process, request
ids, structured logs, metrics, liveness/readiness, idempotent money
writes and a transactional outbox — not in distributed infrastructure the
product does not need yet.

```mermaid
flowchart LR
    Browser["Browser<br/>vanilla HTML/CSS/JS"] -->|HTTPS, session cookie| API["FastAPI app<br/>stateless, X-Request-ID<br/>JSON logs, /metrics"]
    API -->|"one transaction:<br/>business row + outbox event<br/>+ idempotency record"| DB[("SQLite local /<br/>PostgreSQL via Compose<br/>configurable pool")]
    Worker["Outbox worker<br/>python -m app.worker<br/>retry + backoff + dead-letter"] -->|"claim pending<br/>(SKIP LOCKED on PG)"| DB
    Worker --> Sink["Local file sink<br/>(labelled; future:<br/>queue publish)"]
    Prom["Prometheus<br/>(private scrape)"] -->|GET /metrics| API
    LB["Load balancer<br/>(future, step 2)"] -.->|"gate on /readyz"| API
```

- `app/main.py` — auth, business rules, routes, rate limiting, headers,
  idempotency keys, outbox emission, `/healthz` `/readyz` `/metrics`
- `app/observability.py` — request ids, JSON log formatter, Prometheus
  registry (route-template labels only, bounded cardinality)
- `app/worker.py` — transactional-outbox worker: claim, deliver to a
  labelled local sink, exponential backoff, dead-letter after N attempts
- `app/db.py` — SQLAlchemy 2 models, indexes, SQLite pragmas, env-tunable
  PostgreSQL connection pool
- `app/static/` — the interface, styled as a private studio notebook after hours:
  a deep warm bottle-green board, ivory writing, serif display type, mono for
  money and hours; a month ledger line instead of stat cards, a numbered
  roster, an agenda and a charges book with a "Paid" stamp. English,
  responsive, XSS-safe by construction (`textContent` everywhere, strict
  CSP, system fonts only); long lists scroll inside their sheet so the
  page stays compact — see CHANGELOG
- `scripts/seed_demo.py` — simulated demo account for screenshots
- `scripts/benchmark.py` — the reproducible benchmark above
- `scripts/load_test.py` — stdlib-only concurrent load test (throughput,
  p50/p95/p99, errors)
- `docs/SCALING.md` — bottlenecks in order, trigger-based scaling path,
  failure modes; `observability/` holds a sample Prometheus config and
  Grafana dashboard (importable, not yet run against real Grafana here)
- `tests/` — 24 tests: timetable, atomic series, credits, finance,
  pagination, tenant isolation, headers, login rate limiting, request
  ids, metrics, readiness, idempotency replay/conflict, outbox + worker
  retry/dead-letter

Why these libraries: FastAPI for typed validation and OpenAPI for free;
SQLAlchemy 2 for explicit SQL control (the aggregates above are the point);
Argon2id for password hashing; psycopg for PostgreSQL; the official
prometheus-client for metrics exposition instead of hand-rolling the
format. Nothing else — every dependency has to earn its place.

## Business rules

- No overlapping lessons. A weekly series (up to 52) is created whole or not
  at all; editing one occurrence never edits the series.
- Lessons cannot start in the past.
- Cancellation with 24 h notice, or by the teacher, earns a single-use
  makeup credit valid for 60 days. Late student cancellations earn none.
- One charge per student per month; partial payments allowed; never above
  the amount due. Money is stored in integer cents.
- Times are Europe/Madrid wall time, so "Tuesday 17:00" survives DST.
- Archiving a student cancels future lessons and keeps the history.

## API (`/api/v1`)

| Method | Route |
|---|---|
| POST | `/auth/register`, `/auth/login`, `/auth/logout` |
| GET, POST | `/students`, `/lessons`, `/charges` (lists accept `limit`/`offset`) |
| DELETE | `/students/{id}` (archive) |
| POST | `/lessons/{id}/cancel`, `/reschedule`, `/attendance` |
| GET, POST | `/makeup-credits`, `/makeup-credits/{id}/redeem` |
| POST | `/charges/{id}/payments` |
| GET | `/finance/summary?month=YYYY-MM` |
| GET | `/healthz` liveness, `/readyz` readiness, `/metrics` Prometheus (outside `/api/v1`; metrics private-scrape only) |

`POST /charges` and `POST /charges/{id}/payments` accept an optional
`Idempotency-Key` header (1–128 chars, `[A-Za-z0-9._:-]`). Same key +
same payload replays the original 201 with `Idempotency-Replayed: true`;
same key + different payload is a 409.

## Security

Argon2id password hashing with a dummy-hash verify for unknown emails (no
account oracle); server-side sessions storing only the token hash; HttpOnly,
SameSite=Strict cookie; CSRF header on every write; strict CSP and the usual
hardening headers; per-organisation isolation on every query; login rate
limiting (10 failures per IP+email in 5 minutes → 429 with `Retry-After`);
conditional UPDATEs so concurrent requests cannot double-transition a lesson
or double-redeem a credit; row locks serialise booking and payments on
PostgreSQL.

Stated limits: the rate limiter is in-memory, correct for the single-instance
deployment in the Dockerfile (one worker) — multi-instance needs a shared
store or proxy limit (trigger and options in docs/SCALING.md). Schema is
created with `create_all`; Alembic migrations are required before real
data. The outbox sink is a local file, not email/webhooks. `/metrics`
must stay on a private scrape path. No audit log, no password reset, no
email verification yet.

## Out of scope for this MVP

Multiple teachers/assistants, guardians, student editing, editing a future
series, plans and packages, payment corrections, message templates, PDF
invoices, ES/CA localisation, a React/TypeScript frontend.

## Roadmap

1. Alembic migrations before any real data.
2. Audit log and GDPR data-export/erasure for students.
3. Stateless multi-instance behind a load balancer when the measured
   single-worker knee matters, with shared-store rate limiting (Redis or
   proxy) landing in the same step — see docs/SCALING.md.
4. Playwright end-to-end tests; Semgrep/Gitleaks in CI with SHA-pinned actions.
5. Guardian contacts and WhatsApp/email reminders as first-class features.

## License

MIT.
