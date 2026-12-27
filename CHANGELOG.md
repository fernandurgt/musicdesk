# Changelog

## 0.4.1 — 2026-12-25

- Leaner interface: every visible string that did not help decide or act
  was cut — marketing intro and contents list on sign-in, section notes,
  folio numbers, ledger note, makeup-credit explainer, version/MVP badge
  and the technical footer. Labels and buttons shortened (Pending,
  Students, Add, Book, Move, Payment); empty states one short line.
  Simulated data stays labelled once, as a "Demo data" tag in the
  masthead, instead of a "(demo)" suffix repeated on every row.
  Measured in headless Chromium with the demo seed: dashboard visible
  words 584 → 446 (-24%; UI chrome excluding data rows 193 → 45, -77%),
  sign-in 106 → 15 (-86%). Frontend only; API and behaviour unchanged,
  24 tests.

## 0.4.0 — 2026-12-25

- Scalability foundations, deliberately without distributed-infrastructure
  theatre (no Kafka/Kubernetes/microservices for a one-teacher MVP):
  request ids (`X-Request-ID` echoed/generated), structured JSON logs
  without PII, Prometheus `/metrics` with route-template labels and
  outbox gauges, liveness `/healthz` split from readiness `/readyz`
  (503 when the DB is unreachable).
- Idempotent money writes: `Idempotency-Key` on charge creation and
  payments; replay returns the original 201, same key with a different
  payload is a 409, records committed in the business transaction.
- Transactional outbox: `charge.created` / `payment.recorded` /
  `charge.paid_in_full` events written atomically with the business rows;
  `python -m app.worker` delivers at-least-once to a labelled local file
  sink with exponential backoff and dead-letter after 5 attempts
  (SKIP LOCKED claiming on PostgreSQL). Compose gains an opt-in
  `worker` profile and a readiness healthcheck.
- PostgreSQL connection pool tunable by env (`DB_POOL_SIZE`,
  `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT`, `DB_POOL_RECYCLE`); SQLite local
  behaviour unchanged.
- `scripts/load_test.py` (stdlib only) plus measured local numbers in the
  README: 287–412 req/s at 20 concurrent clients, saturating by 50
  (162 req/s, p95 413 ms, 0 errors) — single worker + SQLite on loopback,
  stated as a yardstick, not production capacity.
- `docs/SCALING.md`: bottlenecks in order, trigger-based path
  (stateless instances → shared rate limit → managed PG + pooler → real
  queue via the outbox → CDN → Kubernetes only when a team justifies it),
  component/problem/trigger/cost table and failure modes. Sample
  Prometheus config + Grafana dashboard in `observability/` (importable,
  not yet run against real Grafana here).
- 24 tests (9 new: request ids, metrics, readiness, JSON logs,
  idempotency replay/conflict, outbox emission, worker delivery and
  retry/dead-letter). UI unchanged from v0.3.0 apart from the version
  masthead. New runtime dependency: official prometheus-client.

## 0.3.0 — 2026-12-25

- Interface redesigned with its own identity after screenshot review called
  the generic dark SaaS look out: a private studio notebook after hours — a deep
  warm bottle-green board with faint ruled lines, ivory writing, restrained brass, serif display type, mono
  for money and hours. The uniform stat-card grid became a month ledger
  line; students are a numbered roster, the timetable an agenda with mono
  hours, charges a book with a typographic "Paid" stamp; forms read as
  notebook fichas with small-caps labels. No coloured side bars, gradients,
  glass or glow. The v0.2.1 layout fix is kept: long lists scroll inside
  their sheet, so the page stays compact and charges stay reachable.
- Frontend only: same API, auth, seed and business rules; element ids and
  handlers preserved. Version bumped to 0.3.0 everywhere it is declared
  (API `VERSION`, `pyproject.toml`, UI masthead, health test). The README
  benchmark table still reports the v0.2 measurement.

## 0.2.1 — 2026-12-25

- Layout fix found in dashboard screenshots: the card grid now uses
  `align-items: start`, and long lists (timetable, students, charges,
  makeup credits) scroll inside their card with a styled thin scrollbar
  (`max-height: 24rem`, `20rem` on small screens) instead of stretching
  the page. With the demo seed the page was ~5,524 px tall and Charges
  sat at ~4,469 px; all data is still reachable by scrolling each list,
  and the lists are keyboard-focusable.
- Version bumped to 0.2.1 everywhere it is declared (API `VERSION`,
  `pyproject.toml`, UI badge, health test). No API or behaviour change;
  the benchmark table in the README still reports the v0.2 measurement.

## 0.2.0 — 2026-12-24

- Performance pass with reproducible benchmark (`scripts/benchmark.py`):
  charges listing 485.81 → 66.49 ms (N+1 removed), finance summary
  64.27 → 4.26 ms, 52-lesson series 88.37 → 10.96 ms.
- Login rate limiting, strict CSP and security headers, past-lesson
  validation, pagination caps, gzip and cache headers, `/healthz`.
- Premium English UI with stat cards and a labelled simulated demo seed;
  15 tests, CI with a Docker smoke job, MIT license.
