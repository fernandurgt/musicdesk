import os
import tempfile

os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/test.db"

from datetime import timedelta  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from app.db import now  # noqa: E402
from app.main import app  # noqa: E402

PASSWORD = "a-very-long-password"


def client(email):
    c = TestClient(app, headers={"X-CSRF": "1"})
    r = c.post("/api/v1/auth/register", json={"email": email, "password": PASSWORD})
    assert r.status_code == 201, r.text
    return c


def student(c, name="Joan Example"):
    return c.post("/api/v1/students", json={"name": name, "instrument": "Piano"}).json()["id"]


def when(days, hour=None):
    moment = now() + timedelta(days=days)
    if hour is not None:
        moment = moment.replace(hour=hour, minute=0)
    return moment.replace(microsecond=0).isoformat()


def test_timetable_and_makeup_credit():
    c = client("a@example.es")
    sid = student(c)
    body = {"student_id": sid, "starts_at": when(3), "weeks": 2}
    lesson = c.post("/api/v1/lessons", json=body).json()[0]
    assert c.post("/api/v1/lessons", json=body).status_code == 409  # overlap
    assert c.post(f"/api/v1/lessons/{lesson['id']}/cancel", json={"by": "student"}).json()["credit"]
    assert c.post(f"/api/v1/lessons/{lesson['id']}/cancel", json={"by": "teacher"}).status_code == 409
    cid = c.get("/api/v1/makeup-credits").json()[0]["id"]
    assert c.post(f"/api/v1/makeup-credits/{cid}/redeem", json={"starts_at": when(5)}).status_code == 200
    assert c.post(f"/api/v1/makeup-credits/{cid}/redeem", json={"starts_at": when(6)}).status_code == 409


def test_series_is_all_or_nothing():
    c = client("series@example.es")
    sid = student(c)
    # Occupy week 3, then try to book a 4-week series through it.
    assert (
        c.post("/api/v1/lessons", json={"student_id": sid, "starts_at": when(21, hour=17)}).status_code == 201
    )
    r = c.post("/api/v1/lessons", json={"student_id": sid, "starts_at": when(7, hour=17), "weeks": 4})
    assert r.status_code == 409
    booked = [x for x in c.get("/api/v1/lessons?limit=1000").json() if x["status"] == "scheduled"]
    assert len(booked) == 1  # no partial series leaked in


def test_late_student_cancellation_earns_no_credit():
    c = client("late@example.es")
    sid = student(c)
    lesson = c.post("/api/v1/lessons", json={"student_id": sid, "starts_at": when(0)}).json()
    # starts_at is "now + 0 days" may already be past by booking time; use +2h
    if not isinstance(lesson, list):
        lesson = c.post(
            "/api/v1/lessons",
            json={
                "student_id": sid,
                "starts_at": (now() + timedelta(hours=2)).replace(microsecond=0).isoformat(),
            },
        ).json()
    lesson_id = lesson[0]["id"]
    r = c.post(f"/api/v1/lessons/{lesson_id}/cancel", json={"by": "student"})
    assert r.json() == {"credit": False}


def test_booking_in_the_past_is_rejected():
    c = client("past@example.es")
    sid = student(c)
    r = c.post("/api/v1/lessons", json={"student_id": sid, "starts_at": when(-1)})
    assert r.status_code == 422


def test_reschedule_and_attendance():
    c = client("move@example.es")
    sid = student(c)
    lesson = c.post("/api/v1/lessons", json={"student_id": sid, "starts_at": when(4, hour=18)}).json()[0]
    moved = c.post(f"/api/v1/lessons/{lesson['id']}/reschedule", json={"starts_at": when(6, hour=18)})
    assert moved.status_code == 200
    new_id = moved.json()["id"]
    done = c.post(f"/api/v1/lessons/{new_id}/attendance", json={"status": "completed"})
    assert done.json()["status"] == "completed"
    assert c.post(f"/api/v1/lessons/{new_id}/attendance", json={"status": "no_show"}).status_code == 409


def test_archive_cancels_future_lessons_and_blocks_booking():
    c = client("archive@example.es")
    sid = student(c)
    c.post("/api/v1/lessons", json={"student_id": sid, "starts_at": when(3), "weeks": 3})
    assert c.delete(f"/api/v1/students/{sid}").status_code == 204
    assert c.get("/api/v1/students").json() == []
    scheduled = [x for x in c.get("/api/v1/lessons").json() if x["status"] == "scheduled"]
    assert scheduled == []
    assert c.post("/api/v1/lessons", json={"student_id": sid, "starts_at": when(10)}).status_code == 409


def test_finance_partial_payments_and_overpayment_guard():
    c = client("b@example.es")
    sid = student(c)
    body = {"student_id": sid, "period": "2027-01", "amount": "80.00", "due_date": "2027-01-05"}
    charge = c.post("/api/v1/charges", json=body).json()
    assert charge["paid_cents"] == 0
    assert c.post("/api/v1/charges", json=body).status_code == 409  # one per month

    def pay(v):
        return c.post(
            f"/api/v1/charges/{charge['id']}/payments", json={"amount": v, "method": "bizum"}
        ).status_code

    assert pay("30.00") == 201
    assert pay("60.00") == 409  # would exceed the charge
    assert pay("50.00") == 201
    summary = c.get("/api/v1/finance/summary?month=2027-01").json()
    assert summary == {"expected_cents": 8000, "received_cents": 8000, "pending_cents": 0}
    listed = c.get("/api/v1/charges").json()
    assert listed[0]["paid_cents"] == 8000


def test_summary_does_not_double_count_multiple_payments():
    c = client("summary@example.es")
    sid = student(c)
    charge = c.post(
        "/api/v1/charges",
        json={"student_id": sid, "period": "2027-02", "amount": "90.00", "due_date": "2027-02-05"},
    ).json()
    for amount in ("10.00", "20.00", "30.00"):
        c.post(f"/api/v1/charges/{charge['id']}/payments", json={"amount": amount, "method": "transfer"})
    summary = c.get("/api/v1/finance/summary?month=2027-02").json()
    assert summary == {"expected_cents": 9000, "received_cents": 6000, "pending_cents": 3000}


def test_summary_validates_month_format():
    c = client("month@example.es")
    assert c.get("/api/v1/finance/summary?month=2027-13").status_code == 422
    assert c.get("/api/v1/finance/summary?month=nope").status_code == 422


def test_pagination_caps_and_offsets():
    c = client("pages@example.es")
    for i in range(5):
        student(c, name=f"Student {i}")
    first = c.get("/api/v1/students?limit=2&offset=0").json()
    second = c.get("/api/v1/students?limit=2&offset=2").json()
    assert len(first) == 2 and len(second) == 2
    assert {s["id"] for s in first}.isdisjoint({s["id"] for s in second})
    assert c.get("/api/v1/students?limit=5000").status_code == 422
    assert c.get("/api/v1/students?limit=0").status_code == 422


def test_tenant_isolation_and_csrf():
    a, b = client("c@example.es"), client("d@example.es")
    sid = student(a)
    assert b.get("/api/v1/students").json() == []
    assert b.delete(f"/api/v1/students/{sid}").status_code == 404
    assert TestClient(app).get("/api/v1/students").status_code == 401
    assert a.post("/api/v1/students", json={}, headers={"X-CSRF": "0"}).status_code == 403


def test_security_headers_and_health():
    c = TestClient(app)
    health = c.get("/healthz")
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "version": "0.4.1"}
    page = c.get("/")
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert "x-response-time-ms" in page.headers
    api = client("headers@example.es").get("/api/v1/students")
    assert api.headers["cache-control"] == "no-store"


def test_login_rate_limit_after_repeated_failures():
    c = client("victim@example.es")
    attacker = TestClient(app, headers={"X-CSRF": "1"})
    for _ in range(10):
        r = attacker.post(
            "/api/v1/auth/login", json={"email": "victim@example.es", "password": "wrong-password-1"}
        )
        assert r.status_code == 401
    r = attacker.post("/api/v1/auth/login", json={"email": "victim@example.es", "password": PASSWORD})
    assert r.status_code == 429
    assert r.headers.get("retry-after")
    # A different account from the same client is not locked out.
    other = attacker.post(
        "/api/v1/auth/login", json={"email": "nobody@example.es", "password": "wrong-password-1"}
    )
    assert other.status_code == 401
    assert c.get("/api/v1/students").status_code == 200


def test_duplicate_registration_and_short_password_rejected():
    client("dupe@example.es")
    c = TestClient(app, headers={"X-CSRF": "1"})
    assert (
        c.post("/api/v1/auth/register", json={"email": "dupe@example.es", "password": PASSWORD}).status_code
        == 409
    )
    assert (
        c.post("/api/v1/auth/register", json={"email": "short@example.es", "password": "short"}).status_code
        == 422
    )


def test_student_input_is_trimmed_and_validated():
    c = client("trim@example.es")
    created = c.post("/api/v1/students", json={"name": "  Marta  ", "instrument": " Violin "}).json()
    assert created["name"] == "Marta" and created["instrument"] == "Violin"
    assert c.post("/api/v1/students", json={"name": "", "instrument": "Piano"}).status_code == 422
