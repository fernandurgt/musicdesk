# Scaling MusicDesk — what exists, what breaks first, what comes next

MusicDesk is an MVP for one teacher. This document is the honest scaling
story: the foundations that are already in the code, the bottlenecks in the
order they will actually bite, and the trigger-based path beyond them.
Nothing here is aspirational architecture theatre — no Kafka, no
Kubernetes, no microservices — because none of those solve a problem this
system has yet. Each future component is tied to the signal that would
justify paying for it.

## What is already built (v0.4.0)

| Foundation | Where | Why it matters at scale |
|---|---|---|
| Stateless API process | `app/main.py`; sessions are DB rows (hashed tokens), no in-process session state | Instances can be added behind a load balancer without sticky sessions |
| Request ids | `X-Request-ID` echoed/generated in middleware | One id follows a request through logs; an LB's id is preserved for correlation |
| Structured JSON logs | `app/observability.py` | Machine-ingestible from day one; route template + status + duration, no PII/secrets |
| Prometheus metrics | `GET /metrics` (official client) | Request rate/latency by route template, outbox depth gauges; bounded label cardinality |
| Liveness vs readiness | `GET /healthz` (process only), `GET /readyz` (DB check, 503) | Orchestrator restarts on liveness, routes on readiness; a DB outage does not restart-loop healthy apps |
| Idempotent money writes | `Idempotency-Key` on charge creation and payments | Client retries after timeouts cannot double-charge or double-pay; same key + different payload = 409 |
| Transactional outbox | `outbox_events` written in the business transaction; `python -m app.worker` | Downstream effects (reminders, webhooks) survive crashes; at-least-once with retry/backoff/dead-letter |
| Configurable DB pool | `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT`, `DB_POOL_RECYCLE` (PostgreSQL) | Pool sizing is an operational knob, not a code change |
| Pagination caps, aggregate queries, composite indexes | list endpoints, charges/summary | Read cost stays flat as rows grow; no N+1 to melt the DB under concurrency |
| Reproducible load test | `scripts/load_test.py` (stdlib only) | Saturation is measured, not guessed |

## Measured today (local, honest caveats)

`scripts/load_test.py`, read mix (charges/students/lessons/summary/health),
1,000 requests, demo seed, **one uvicorn worker, SQLite, loopback, shared
1.5-CPU sandbox** — a regression yardstick, not production capacity:

| Concurrency | Throughput | p50 | p95 | p99 | Errors |
|---:|---:|---:|---:|---:|---:|
| 20 (run 1) | 286.6 req/s | 56.7 ms | 149.5 ms | 190.4 ms | 0 |
| 20 (run 2) | 411.9 req/s | 46.7 ms | 77.5 ms | 91.3 ms | 0 |
| 50 | 161.9 req/s | 298.4 ms | 412.7 ms | 481.9 ms | 0 |

Two lessons, both expected: run-to-run variance is large on shared CPU
(report ranges, not single numbers), and past ~20 concurrent clients a
single worker + SQLite stops gaining throughput and only queues — latency
climbs while errors stay at zero. That knee is the first bottleneck below,
found by measurement rather than by adding infrastructure first.

## Bottlenecks, in the order they will bite

1. **Single process / SQLite write serialisation.** One uvicorn worker;
   SQLite allows one writer at a time (WAL helps readers). Fine for one
   teacher; the first real ceiling. *Signal:* p95 rising with concurrency
   while CPU is saturated (exactly the 50-client row above).
2. **In-memory login rate limiter.** Correct for one instance; with N
   instances an attacker gets N× the attempts, and limits reset on deploy.
   *Signal:* second app instance goes live.
3. **Database connections.** Each instance holds `pool + overflow`
   connections (default 15). Instances × 15 must fit the Postgres limit;
   past that, connection queueing (`DB_POOL_TIMEOUT`) becomes the latency.
   *Signal:* pool wait time / `pool_timeout` errors, DB `max_connections`
   approaching.
4. **Outbox polling.** The worker polls every 5 s and delivers to a local
   file sink. Latency floor ~poll interval; throughput bounded by one
   worker's claim loop (SKIP LOCKED allows more workers on PostgreSQL).
   *Signal:* outbox pending gauge growing, delivery lag matters (reminders
   must land in seconds, or fan-out to several consumers appears).
5. **No cache layer.** Every read hits the DB. The aggregate queries are
   cheap, but a hot summary/roster read at high RPS would eventually want
   a short-TTL cache — with invalidation thought through, not bolted on.
   *Signal:* DB CPU dominated by identical reads.
6. **Static assets from the app process.** HTML/CSS/JS are small; at real
   traffic they belong on a CDN/object storage so app CPU serves only API.
   *Signal:* bandwidth/CPU spent on static files, users far from the region.
7. **Schema changes without migrations.** `create_all` creates new tables
   but does not alter existing ones. Before real data: Alembic. This is a
   correctness/operations limit, not throughput — listed because it gates
   every deploy that changes a column.

## The path, by trigger (not by fashion)

| Step | Component | Problem it solves | Trigger to adopt | Cost / new failure mode |
|---|---|---|---|---|
| 1 | PostgreSQL (already supported via Compose) + Alembic | Concurrent writers, row locks, migrations | First real user data / second teacher | Operating a DB: backups, upgrades, connection budget |
| 2 | 2+ stateless app instances behind an LB, readiness-gated | Single-process CPU ceiling, zero-downtime deploys | p95 knee at one worker (measured above) or deploy downtime hurts | Rate limiter must move out (step 3); metrics scraped per instance |
| 3 | Redis (or proxy-level limiting) | Shared rate limit + optional short-TTL read cache | Step 2 goes live | Another stateful service; cache invalidation bugs; Redis down = decide fail-open vs fail-closed per use |
| 4 | Managed PostgreSQL + pooler (PgBouncer / provider pooler) | Connection multiplication, failover, PITR backups | Instances × pool nears DB limit, or RPO/RTO requirements appear | Money; pooler transaction-mode caveats (prepared statements, advisory locks) |
| 5 | Real queue (SQS / RabbitMQ) fed by the outbox | Delivery lag, fan-out, consumer isolation | Outbox pending gauge grows or >1 consumer / sub-second delivery needed | At-least-once everywhere: idempotent consumers, DLQ operations, ordering is per-aggregate at best |
| 6 | Object storage + CDN for static assets (and future PDFs/exports) | App CPU/bandwidth on static, geographic latency | Static traffic measurable, or file features land | Cache invalidation/versioned URLs; another vendor surface |
| 7 | Kubernetes | Scheduling, autoscaling, multi-service operations | Several services + a team that operates them; deploy/rollback pain measured | Real operational tax; pointless for one container — a PaaS/VM with Compose or systemd wins until then |
| — | Microservices / Kafka | Independent scaling/ownership of bounded contexts; event streaming at high volume | Separate teams stepping on each other, or event volume orders of magnitude beyond a teacher's desk | Distributed transactions, schema governance, on-call surface. Not on this roadmap for this product |

The outbox is the deliberate bridge: step 5 changes the worker's sink from
a local file to a queue publish, and nothing in the API or schema changes.
Likewise idempotency keys and request ids are cheap now and painful to
retrofit once clients depend on the API.

## Failure modes and current behaviour

| Failure | Behaviour today | Gap / next step |
|---|---|---|
| DB down | `/readyz` 503 (LB drains instance), `/healthz` stays 200 (no restart loop), `/metrics` still answers with last gauge values | Alert on readiness flapping; managed PG failover (step 4) |
| Client timeout after payment POST | Retry with same `Idempotency-Key` replays original 201 | Clients must actually send the key; key retention sweep after 24–48 h |
| Crash between commit and notification | Impossible to lose: outbox row committed with the payment; worker delivers after restart | Consumer dedupes by event id (at-least-once) |
| Sink/consumer down | Exponential backoff (30 s base, ×2, 1 h cap), dead-letter after 5 attempts with `last_error` kept; `musicdesk_outbox_dead_events` gauge | Alert on dead > 0; replay tooling for dead rows |
| Traffic spike | Pagination caps and aggregate queries bound per-request DB cost; pool timeout queues instead of erroring instantly | Autoscaling (step 2/7); load-shed with 429/503 + `Retry-After` on writes if needed |
| Slow query regression | Histogram by route template shows which endpoint bent; `X-Response-Time-ms` per response | `pg_stat_statements` + slow-query log on managed PG; EXPLAIN in review for new list endpoints |
| Bad deploy | Stateless process, readiness gate keeps a broken instance out of rotation | Automated rollback on readiness failure; migration discipline (Alembic expand/contract) |
| Metrics endpoint exposed publicly | Contains no PII, but reveals traffic shape | Scrape from localhost/private network only; never route `/metrics` on the public ingress |

## Operating notes

- **Alerts worth having first:** readiness failing > 2 min, 5xx rate by
  route, p95 latency by route, outbox pending age/depth, outbox dead > 0,
  DB connections vs limit. (Sample Prometheus config and a Grafana
  dashboard JSON live in `observability/` — importable, not yet run
  against a real Grafana here.)
- **Logs:** JSON to stdout, `LOG_LEVEL` env; ship with whatever collector
  the platform provides. Correlate by `request_id`.
- **Pool arithmetic:** total DB connections ≈ instances ×
  (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`) + worker(s). Keep headroom for
  migrations/admin sessions.
- **Idempotency records** grow one row per keyed write; add a retention
  job (delete > 48 h) before volume makes the table interesting.
