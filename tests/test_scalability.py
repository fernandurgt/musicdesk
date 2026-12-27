"""Scalability slice tests: observability, idempotency, outbox worker."""

import json
import logging
import os
import tempfile

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/test.db")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.db import OutboxEvent, Session, User, now  # noqa: E402
from app.main import app, db  # noqa: E402
from app.observability import JsonLogFormatter  # noqa: E402
from app.worker import process_once  # noqa: E402

PASSWORD = "a-very-long-password"


def client(email):
    c = TestClient(app, headers={"X-CSRF": "1"})
    r = c.post("/api/v1/auth/register", json={"email": email, "password": PASSWORD})
    assert r.status_code == 201, r.text
    return c


def make_charge(c, amount="80.00", period="2027-03", key=None):
    sid = c.post("/api/v1/students", json={"name": "Joan Example", "instrument": "Piano"}).json()["id"]
    headers = {"Idempotency-Key": key} if key else {}
    body = {"student_id": sid, "period": period, "amount": amount, "due_date": "2027-03-05"}
    return sid, body, c.post("/api/v1/charges", json=body, headers=headers)


def drain_outbox():
    return process_once(sink=lambda event: None)


def test_request_id_echoed_generated_and_sanitised():
    c = TestClient(app)
    echoed = c.get("/healthz", headers={"X-Request-ID": "lb-abc-123"})
    assert echoed.headers["x-request-id"] == "lb-abc-123"
    generated = c.get("/healthz")
    assert len(generated.headers["x-request-id"]) == 32  # uuid4 hex
    hostile = c.get("/healthz", headers={"X-Request-ID": "bad id with spaces\r\nInjected: 1"})
    assert hostile.headers["x-request-id"] != "bad id with spaces\r\nInjected: 1"
    assert " " not in hostile.headers["x-request-id"]


def test_metrics_expose_route_templates_and_outbox_gauges():
    c = client("metrics@example.es")
    assert c.get("/api/v1/students").status_code == 200
    r = TestClient(app).get("/metrics")
    assert r.status_code == 200
    assert "text/plain" in r.headers["content-type"]
    body = r.text
    assert 'musicdesk_http_requests_total{method="GET",route="/api/v1/students",status="200"}' in body
    assert "musicdesk_http_request_duration_seconds_bucket" in body
    assert "musicdesk_outbox_pending_events" in body
    assert "musicdesk_outbox_dead_events" in body
    # No raw ids or emails as label values: cardinality stays bounded.
    assert "metrics@example.es" not in body


def test_readyz_ok_and_503_when_database_down():
    c = TestClient(app)
    ok = c.get("/readyz")
    assert ok.status_code == 200
    assert ok.json() == {"status": "ready", "database": "ok", "version": "0.4.1"}
    # Liveness must not depend on the DB.
    assert c.get("/healthz").status_code == 200

    class BrokenSession:
        def execute(self, *_args):
            raise RuntimeError("connection refused (simulated)")

    def broken_db():
        yield BrokenSession()

    app.dependency_overrides[db] = broken_db
    try:
        down = c.get("/readyz")
    finally:
        app.dependency_overrides.pop(db, None)
    assert down.status_code == 503
    assert down.json()["status"] == "not_ready"
    assert "connection refused" not in down.text  # no internals leaked


def test_structured_log_line_is_json_without_pii_fields():
    record = logging.LogRecord(
        name="musicdesk", level=logging.INFO, pathname=__file__, lineno=1,
        msg="http_request", args=(), exc_info=None,
    )
    record.fields = {"method": "GET", "route": "/api/v1/charges/{id}/payments",
                     "status": 201, "duration_ms": 3.2}
    line = json.loads(JsonLogFormatter().format(record))
    assert line["msg"] == "http_request"
    assert line["route"] == "/api/v1/charges/{id}/payments"
    assert line["status"] == 201
    assert "request_id" in line and "ts" in line


def test_charge_idempotency_replay_conflict_and_bad_key():
    c = client("idem-charge@example.es")
    sid, body, first = make_charge(c, key="charge-2027-03-joan")
    assert first.status_code == 201, first.text
    replay = c.post("/api/v1/charges", json=body, headers={"Idempotency-Key": "charge-2027-03-joan"})
    assert replay.status_code == 201
    assert replay.headers.get("idempotency-replayed") == "true"
    assert replay.json()["id"] == first.json()["id"]
    assert len(c.get("/api/v1/charges").json()) == 1  # no duplicate created

    different = {**body, "amount": "90.00"}
    conflict = c.post("/api/v1/charges", json=different, headers={"Idempotency-Key": "charge-2027-03-joan"})
    assert conflict.status_code == 409

    bad = c.post("/api/v1/charges", json={**body, "period": "2027-04"},
                 headers={"Idempotency-Key": "bad key!"})
    assert bad.status_code == 422
    assert sid  # student created once, reused above


def test_payment_idempotency_replay_after_settling():
    c = client("idem-pay@example.es")
    _sid, _body, charge = make_charge(c, period="2027-05")
    charge_id = charge.json()["id"]
    pay_body = {"amount": "80.00", "method": "bizum"}
    first = c.post(f"/api/v1/charges/{charge_id}/payments", json=pay_body,
                   headers={"Idempotency-Key": "pay-1"})
    assert first.status_code == 201, first.text
    # The charge is now settled: without the key this retry would 409 as an
    # overpayment. With the key it must replay the original 201.
    replay = c.post(f"/api/v1/charges/{charge_id}/payments", json=pay_body,
                    headers={"Idempotency-Key": "pay-1"})
    assert replay.status_code == 201
    assert replay.json()["id"] == first.json()["id"]
    summary = c.get("/api/v1/finance/summary?month=2027-05").json()
    assert summary == {"expected_cents": 8000, "received_cents": 8000, "pending_cents": 0}

    conflict = c.post(f"/api/v1/charges/{charge_id}/payments",
                      json={"amount": "10.00", "method": "cash"},
                      headers={"Idempotency-Key": "pay-1"})
    assert conflict.status_code == 409


def test_outbox_events_written_with_business_rows():
    drain_outbox()
    c = client("outbox@example.es")
    _sid, _body, charge = make_charge(c, period="2027-06")
    charge_id = charge.json()["id"]
    c.post(f"/api/v1/charges/{charge_id}/payments", json={"amount": "80.00", "method": "transfer"})
    with Session() as s:
        uid = s.scalar(select(User.id).where(User.email == "outbox@example.es"))
        events = list(s.scalars(
            select(OutboxEvent).where(OutboxEvent.org_id == uid).order_by(OutboxEvent.id)
        ))
    assert [e.event_type for e in events] == ["charge.created", "payment.recorded", "charge.paid_in_full"]
    assert all(e.status == "pending" for e in events)
    payload = json.loads(events[0].payload_json)
    assert payload["charge_id"] == charge_id and payload["amount_cents"] == 8000
    # Payloads carry ids/amounts only, never the student's name.
    assert "Joan" not in events[0].payload_json


def test_worker_delivers_and_marks_done():
    drain_outbox()
    c = client("worker@example.es")
    make_charge(c, period="2027-07")
    delivered = []
    counts = process_once(sink=lambda event: delivered.append(event.event_type))
    assert counts == {"done": 1, "retried": 0, "dead": 0}
    assert delivered == ["charge.created"]
    # Second pass: nothing due, nothing redelivered.
    assert process_once(sink=lambda event: delivered.append(event.event_type))["done"] == 0
    assert delivered == ["charge.created"]


def test_worker_retries_with_backoff_then_dead_letters():
    drain_outbox()
    c = client("worker-retry@example.es")
    with Session() as s:
        uid = s.scalar(select(User.id).where(User.email == "worker-retry@example.es"))
        event = OutboxEvent(
            org_id=uid, event_type="charge.created", aggregate_type="charge", aggregate_id=999,
            payload_json="{}", status="pending", next_attempt_at=now(),
        )
        s.add(event)
        s.commit()
        event_id = event.id

    def failing(_event):
        raise RuntimeError("sink unavailable (simulated)")

    first = process_once(sink=failing, max_attempts=2, backoff_base=0)
    assert first == {"done": 0, "retried": 1, "dead": 0}
    with Session() as s:
        row = s.get(OutboxEvent, event_id)
        assert row.status == "pending" and row.attempts == 1
        assert "sink unavailable" in row.last_error

    second = process_once(sink=failing, max_attempts=2, backoff_base=0)
    assert second == {"done": 0, "retried": 0, "dead": 1}
    with Session() as s:
        row = s.get(OutboxEvent, event_id)
        assert row.status == "dead" and row.attempts == 2
    # Dead events are not retried again.
    assert process_once(sink=failing, max_attempts=2, backoff_base=0) == {
        "done": 0, "retried": 0, "dead": 0
    }
    assert c.get("/api/v1/students").status_code == 200
