"""MusicDesk API v0.4.1 — one teacher, one timetable, no double bookings.

Performance notes (measured, see scripts/benchmark.py):
- Charge lists and the finance summary use ONE aggregate query each
  (LEFT JOIN + GROUP BY) instead of one query per charge (the old N+1).
- A weekly series validates once, locks once and checks conflicts with a
  single range query, then inserts in bulk — all-or-nothing.
- Every list endpoint is paginated with a hard cap.
"""

import hashlib
import json
import os
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, NaiveDatetime, field_validator
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError

from .db import (
    Base,
    Charge,
    Credit,
    IdempotencyRecord,
    Lesson,
    OutboxEvent,
    Payment,
    Session,
    Student,
    Token,
    User,
    engine,
    now,
)
from .observability import (
    OUTBOX_DEAD,
    OUTBOX_PENDING,
    REQUEST_ID_HEADER,
    configure_logging,
    logger,
    new_request_id,
    record_http,
    render_metrics,
    request_id_var,
    route_template,
)

VERSION = "0.4.1"
configure_logging()
Base.metadata.create_all(engine)
app = FastAPI(title="MusicDesk", version=VERSION)
app.add_middleware(GZipMiddleware, minimum_size=1024)
ph = PasswordHasher()
DUMMY = ph.hash("dummy-password")


def sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --- login rate limiting -------------------------------------------------
# In-memory sliding window per (IP, email): correct for the single-instance
# MVP deployment. A multi-instance deployment needs a shared store (Redis)
# or a reverse-proxy limit; that limit is stated in the README, not hidden.
LOGIN_MAX_FAILURES = 10
LOGIN_WINDOW_SECONDS = 300
_failures: dict[str, deque] = defaultdict(deque)


def _rate_key(request: Request, email: str) -> str:
    ip = request.client.host if request.client else "unknown"
    return f"{ip}:{email.lower()}"


def check_rate_limit(request: Request, email: str) -> None:
    bucket = _failures[_rate_key(request, email)]
    cutoff = time.monotonic() - LOGIN_WINDOW_SECONDS
    while bucket and bucket[0] < cutoff:
        bucket.popleft()
    if len(bucket) >= LOGIN_MAX_FAILURES:
        raise HTTPException(
            429,
            "Too many failed attempts. Try again in a few minutes.",
            headers={"Retry-After": str(LOGIN_WINDOW_SECONDS)},
        )


def record_failure(request: Request, email: str) -> None:
    _failures[_rate_key(request, email)].append(time.monotonic())


@app.middleware("http")
async def observability_and_security_headers(request: Request, call_next):
    # One middleware, one pass: request id in/out, structured access log,
    # Prometheus counter/histogram, then the hardening headers. The route
    # template (not the raw path) is what gets logged and labelled, so ids
    # in URLs never become log noise or metric cardinality.
    rid = new_request_id(request.headers.get(REQUEST_ID_HEADER))
    token = request_id_var.set(rid)
    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
    except Exception:
        duration = time.perf_counter() - started
        route = route_template(request.scope)
        record_http(request.method, route, status, duration)
        logger.exception(
            "http_request_failed",
            extra={"fields": {"method": request.method, "route": route, "status": status,
                              "duration_ms": round(duration * 1000, 1)}},
        )
        request_id_var.reset(token)
        raise
    duration = time.perf_counter() - started
    route = route_template(request.scope)
    record_http(request.method, route, status, duration)
    # Health/metrics scrapes would drown the access log; they are counted in
    # metrics but not logged line by line.
    if route not in ("/healthz", "/readyz", "/metrics"):
        logger.info(
            "http_request",
            extra={"fields": {"method": request.method, "route": route, "status": status,
                              "duration_ms": round(duration * 1000, 1)}},
        )
    request_id_var.reset(token)
    response.headers[REQUEST_ID_HEADER] = rid
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["X-Response-Time-ms"] = f"{(time.perf_counter() - started) * 1000:.1f}"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    elif request.url.path.endswith((".js", ".css")):
        response.headers["Cache-Control"] = "public, max-age=3600"
    if not request.url.path.startswith("/docs"):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; base-uri 'self'; form-action 'self'"
        )
    return response


def db():
    with Session() as s:
        yield s


def csrf(x_csrf: str | None = Header(None)):
    if x_csrf != "1":  # a header another site cannot send without CORS preflight
        raise HTTPException(403, "Missing X-CSRF header")


def org(session: str = Cookie(""), s=Depends(db)) -> int:
    token = s.get(Token, sha(session)) if session else None
    if not token or token.expires_at < now():
        raise HTTPException(401, "Invalid or expired session")
    return token.user_id


def own(s, model, obj_id, oid):
    obj = s.scalar(select(model).where(model.id == obj_id, model.org_id == oid))
    if not obj:
        raise HTTPException(404, "Not found")
    return obj


Limit = Annotated[int, Query(ge=1, le=1000)]
Offset = Annotated[int, Query(ge=0)]


@app.get("/healthz", include_in_schema=False)
def healthz():
    """Liveness: the process is up and answering. Deliberately no DB check —
    a database outage must not make an orchestrator kill/restart healthy
    app processes in a loop; that signal belongs to readiness."""
    return {"status": "ok", "version": VERSION}


@app.get("/readyz", include_in_schema=False)
def readyz(s=Depends(db)):
    """Readiness: this instance can actually serve traffic (DB reachable).

    Load balancers / orchestrators should route on this, restart on
    /healthz. 503 (not 500) so callers read it as 'try another instance /
    wait', and the body stays free of connection details.
    """
    try:
        s.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001 - any DB failure means not ready
        logger.warning("readiness check failed: database unreachable")
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "database": "unreachable", "version": VERSION},
        )
    return {"status": "ready", "database": "ok", "version": VERSION}


@app.get("/metrics", include_in_schema=False)
def metrics(s=Depends(db)):
    """Prometheus exposition. No PII, but traffic volumes are operational
    data: scrape it from localhost / the private network only, never expose
    it on the public ingress (see docs/SCALING.md)."""
    try:
        pending = s.scalar(
            select(func.count()).select_from(OutboxEvent).where(OutboxEvent.status == "pending")
        )
        dead = s.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.status == "dead"))
        OUTBOX_PENDING.set(pending or 0)
        OUTBOX_DEAD.set(dead or 0)
    except Exception:  # noqa: BLE001 - metrics must answer even if DB is down
        logger.warning("outbox gauge refresh failed; serving last values")
    body, content_type = render_metrics()
    return Response(content=body, media_type=content_type)


class Auth(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=200)
    password: str = Field(min_length=12, max_length=128)


def login_session(s, res: Response, uid: int):
    token = secrets.token_urlsafe(32)
    s.add(Token(token_hash=sha(token), user_id=uid, expires_at=now() + timedelta(days=7)))
    s.commit()
    res.set_cookie(
        "session",
        token,
        httponly=True,
        samesite="strict",
        max_age=604800,
        secure=os.getenv("COOKIE_SECURE") == "true",
        path="/",
    )


@app.post("/api/v1/auth/register", status_code=201, dependencies=[Depends(csrf)])
def register(d: Auth, res: Response, s=Depends(db)):
    user = User(email=d.email.lower(), password_hash=ph.hash(d.password))
    s.add(user)
    try:
        s.commit()
    except IntegrityError:
        s.rollback()
        raise HTTPException(409, "Could not create the account") from None
    login_session(s, res, user.id)
    return {"email": user.email}


@app.post("/api/v1/auth/login", dependencies=[Depends(csrf)])
def login(d: Auth, request: Request, res: Response, s=Depends(db)):
    check_rate_limit(request, d.email)
    user = s.scalar(select(User).where(User.email == d.email.lower()))
    try:
        # Verify against a dummy hash for unknown emails: same cost, no oracle.
        ph.verify(user.password_hash if user else DUMMY, d.password)
    except VerifyMismatchError:
        user = None
    if not user:
        record_failure(request, d.email)
        raise HTTPException(401, "Invalid credentials")
    _failures.pop(_rate_key(request, d.email), None)
    login_session(s, res, user.id)
    return {"email": user.email}


@app.post("/api/v1/auth/logout", status_code=204, dependencies=[Depends(csrf)])
def logout(res: Response, session: str = Cookie(""), s=Depends(db)):
    if token := s.get(Token, sha(session)):
        s.delete(token)
        s.commit()
    res.delete_cookie("session", path="/")


class StudentIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    instrument: str = Field(min_length=1, max_length=50)
    phone: str = Field("", max_length=30)

    @field_validator("name", "instrument", "phone")
    @classmethod
    def strip(cls, v: str) -> str:
        return v.strip()


@app.get("/api/v1/students")
def students(limit: Limit = 500, offset: Offset = 0, oid=Depends(org), s=Depends(db)):
    q = (
        select(Student)
        .where(Student.org_id == oid, Student.active)
        .order_by(Student.name, Student.id)
        .limit(limit)
        .offset(offset)
    )
    return [x.dict() for x in s.scalars(q)]


@app.post("/api/v1/students", status_code=201, dependencies=[Depends(csrf)])
def add_student(d: StudentIn, oid=Depends(org), s=Depends(db)):
    student = Student(org_id=oid, **d.model_dump())
    s.add(student)
    s.commit()
    return student.dict()


@app.delete("/api/v1/students/{id}", status_code=204, dependencies=[Depends(csrf)])
def archive(id: int, oid=Depends(org), s=Depends(db)):
    own(s, Student, id, oid).active = False
    s.execute(
        update(Lesson)
        .where(
            Lesson.student_id == id,
            Lesson.org_id == oid,
            Lesson.status == "scheduled",
            Lesson.starts_at > now(),
        )
        .values(status="cancelled")
    )
    s.commit()


def _lock_agenda(s, oid):
    # Serialises booking per teacher on PostgreSQL (row lock). On SQLite the
    # database write lock gives the same effect for a single instance.
    s.scalar(select(User).where(User.id == oid).with_for_update())


def book(s, oid, student_id, start, minutes, original_id=None):
    """Book one lesson. Caller commits."""
    if start < now():
        raise HTTPException(422, "Lessons cannot start in the past")
    if not own(s, Student, student_id, oid).active:
        raise HTTPException(409, "Student is archived")
    _lock_agenda(s, oid)
    end = start + timedelta(minutes=minutes)
    clash = s.scalar(
        select(Lesson.id)
        .where(
            Lesson.org_id == oid,
            Lesson.status.in_(["scheduled", "completed"]),
            Lesson.starts_at < end,
            Lesson.ends_at > start,
        )
        .limit(1)
    )
    if clash:
        raise HTTPException(409, f"Time conflict at {start:%d/%m %H:%M}")
    lesson = Lesson(org_id=oid, student_id=student_id, starts_at=start, ends_at=end, original_id=original_id)
    s.add(lesson)
    s.flush()
    return lesson


def book_series(s, oid, student_id, first_start, minutes, weeks):
    """Book a weekly series atomically with O(1) validation queries.

    One student check, one agenda lock, one range query for every existing
    lesson that could clash with any occurrence, then a bulk insert.
    """
    if first_start < now():
        raise HTTPException(422, "Lessons cannot start in the past")
    if not own(s, Student, student_id, oid).active:
        raise HTTPException(409, "Student is archived")
    _lock_agenda(s, oid)
    starts = [first_start + timedelta(weeks=i) for i in range(weeks)]
    duration = timedelta(minutes=minutes)
    existing = s.execute(
        select(Lesson.starts_at, Lesson.ends_at).where(
            Lesson.org_id == oid,
            Lesson.status.in_(["scheduled", "completed"]),
            Lesson.starts_at < starts[-1] + duration,
            Lesson.ends_at > starts[0],
        )
    ).all()
    for start in starts:
        end = start + duration
        if any(e_start < end and e_end > start for e_start, e_end in existing):
            raise HTTPException(409, f"Time conflict at {start:%d/%m %H:%M}")
    lessons = [
        Lesson(org_id=oid, student_id=student_id, starts_at=start, ends_at=start + duration)
        for start in starts
    ]
    s.add_all(lessons)
    s.flush()
    return lessons


class Slot(BaseModel):
    starts_at: NaiveDatetime
    minutes: int = Field(60, ge=15, le=240)


class LessonIn(Slot):
    student_id: int
    weeks: int = Field(1, ge=1, le=52)


@app.get("/api/v1/lessons")
def lessons(limit: Limit = 200, offset: Offset = 0, oid=Depends(org), s=Depends(db)):
    q = (
        select(Lesson)
        .where(Lesson.org_id == oid, Lesson.starts_at >= now() - timedelta(days=7))
        .order_by(Lesson.starts_at, Lesson.id)
        .limit(limit)
        .offset(offset)
    )
    return [x.dict() for x in s.scalars(q)]


@app.post("/api/v1/lessons", status_code=201, dependencies=[Depends(csrf)])
def add_lessons(d: LessonIn, oid=Depends(org), s=Depends(db)):
    made = book_series(s, oid, d.student_id, d.starts_at, d.minutes, d.weeks)
    s.commit()  # all or nothing
    return [x.dict() for x in made]


def scheduled(s, lesson_id, oid):
    lesson = own(s, Lesson, lesson_id, oid)
    # Conditional UPDATE: only one concurrent request can transition the lesson.
    rowcount = s.execute(
        update(Lesson).where(Lesson.id == lesson_id, Lesson.status == "scheduled").values(status="scheduled")
    ).rowcount
    if not rowcount:
        raise HTTPException(409, "Lesson is no longer scheduled")
    return lesson


class Cancel(BaseModel):
    by: Literal["student", "teacher"]


@app.post("/api/v1/lessons/{id}/cancel", dependencies=[Depends(csrf)])
def cancel(id: int, d: Cancel, oid=Depends(org), s=Depends(db)):
    lesson = scheduled(s, id, oid)
    lesson.status = "cancelled"
    credit = d.by == "teacher" or lesson.starts_at - now() >= timedelta(hours=24)
    if credit:
        s.add(
            Credit(
                org_id=oid,
                student_id=lesson.student_id,
                source_lesson_id=lesson.id,
                expires_at=now() + timedelta(days=60),
            )
        )
    s.commit()
    return {"credit": credit}


@app.post("/api/v1/lessons/{id}/reschedule", dependencies=[Depends(csrf)])
def reschedule(id: int, d: Slot, oid=Depends(org), s=Depends(db)):
    lesson = scheduled(s, id, oid)
    lesson.status = "rescheduled"
    s.flush()
    new = book(s, oid, lesson.student_id, d.starts_at, d.minutes, lesson.id)
    s.commit()
    return new.dict()


class Attendance(BaseModel):
    status: Literal["completed", "no_show"]


@app.post("/api/v1/lessons/{id}/attendance", dependencies=[Depends(csrf)])
def attendance(id: int, d: Attendance, oid=Depends(org), s=Depends(db)):
    lesson = scheduled(s, id, oid)
    lesson.status = d.status
    s.commit()
    return lesson.dict()


@app.get("/api/v1/makeup-credits")
def credits(limit: Limit = 500, offset: Offset = 0, oid=Depends(org), s=Depends(db)):
    q = (
        select(Credit)
        .where(Credit.org_id == oid, Credit.used_by_lesson_id.is_(None), Credit.expires_at > now())
        .order_by(Credit.expires_at, Credit.id)
        .limit(limit)
        .offset(offset)
    )
    return [x.dict() for x in s.scalars(q)]


@app.post("/api/v1/makeup-credits/{id}/redeem", dependencies=[Depends(csrf)])
def redeem(id: int, d: Slot, oid=Depends(org), s=Depends(db)):
    credit = own(s, Credit, id, oid)
    new = book(s, oid, credit.student_id, d.starts_at, d.minutes, credit.source_lesson_id)
    rowcount = s.execute(
        update(Credit)
        .where(Credit.id == id, Credit.used_by_lesson_id.is_(None), Credit.expires_at > now())
        .values(used_by_lesson_id=new.id)
    ).rowcount
    if not rowcount:
        s.rollback()
        raise HTTPException(409, "Credit already used or expired")
    s.commit()
    return new.dict()


Money = Field(gt=0, le=100000, decimal_places=2)


class ChargeIn(BaseModel):
    student_id: int
    period: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    amount: Decimal = Money
    due_date: date


class PaymentIn(BaseModel):
    amount: Decimal = Money
    method: Literal["cash", "bizum", "transfer", "card"]


def paid_total(s, charge_id) -> int:
    return s.scalar(
        select(func.coalesce(func.sum(Payment.amount_cents), 0)).where(Payment.charge_id == charge_id)
    )


# --- idempotency + transactional outbox -----------------------------------
# Money writes accept an Idempotency-Key: a client that times out and
# retries with the same key gets the original response back instead of a
# duplicate charge/payment. Same key + different payload is a client bug
# and answers 409. Keys are scoped per organisation and endpoint, and the
# record is written in the same transaction as the business row, guarded by
# a unique constraint so racing retries cannot both succeed.
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _fingerprint(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _idempotent_replay(s, oid: int, endpoint: str, key: str | None, fingerprint: str):
    """Return the stored response for a replayed key, or None to proceed."""
    if key is None:
        return None
    if not _IDEMPOTENCY_KEY.match(key):
        raise HTTPException(422, "Invalid Idempotency-Key header")
    record = s.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.org_id == oid,
            IdempotencyRecord.endpoint == endpoint,
            IdempotencyRecord.key == key,
        )
    )
    if record is None:
        return None
    if record.request_hash != fingerprint:
        raise HTTPException(409, "Idempotency-Key already used with a different payload")
    return JSONResponse(
        status_code=record.status_code,
        content=json.loads(record.response_json),
        headers={"Idempotency-Replayed": "true"},
    )


def _store_idempotent(s, oid: int, endpoint: str, key: str | None, fingerprint: str, status: int, body: dict):
    if key is not None:
        s.add(
            IdempotencyRecord(
                org_id=oid,
                endpoint=endpoint,
                key=key,
                request_hash=fingerprint,
                status_code=status,
                response_json=json.dumps(body, default=str),
            )
        )


def _emit(s, oid: int, event_type: str, aggregate_type: str, aggregate_id: int, payload: dict):
    """Queue an outbox event in the caller's transaction (caller commits).

    Payloads carry ids and amounts only — no names or contact data — so the
    sink/queue downstream never becomes a second copy of personal data.
    """
    s.add(
        OutboxEvent(
            org_id=oid,
            event_type=event_type,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            payload_json=json.dumps(payload, default=str),
        )
    )


@app.get("/api/v1/charges")
def charges(limit: Limit = 500, offset: Offset = 0, oid=Depends(org), s=Depends(db)):
    """One aggregate query for the whole page — no per-charge round trips."""
    paid = func.coalesce(func.sum(Payment.amount_cents), 0).label("paid_cents")
    q = (
        select(Charge, paid)
        .outerjoin(Payment, Payment.charge_id == Charge.id)
        .where(Charge.org_id == oid)
        .group_by(Charge.id)
        .order_by(Charge.due_date, Charge.id)
        .limit(limit)
        .offset(offset)
    )
    return [{**charge.dict(), "paid_cents": int(paid_cents)} for charge, paid_cents in s.execute(q)]


@app.post("/api/v1/charges", status_code=201, dependencies=[Depends(csrf)])
def add_charge(
    d: ChargeIn,
    oid=Depends(org),
    s=Depends(db),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    endpoint = "POST /api/v1/charges"
    fingerprint = _fingerprint(d.model_dump())
    replay = _idempotent_replay(s, oid, endpoint, idempotency_key, fingerprint)
    if replay is not None:
        return replay
    own(s, Student, d.student_id, oid)
    charge = Charge(
        org_id=oid,
        student_id=d.student_id,
        period=d.period,
        amount_cents=int(d.amount * 100),
        due_date=d.due_date,
    )
    try:
        s.add(charge)
        s.flush()  # id available for the event + stored response, same transaction
        body = {**charge.dict(), "due_date": charge.due_date.isoformat(), "paid_cents": 0}
        _emit(
            s, oid, "charge.created", "charge", charge.id,
            {"charge_id": charge.id, "student_id": d.student_id, "period": d.period,
             "amount_cents": charge.amount_cents},
        )
        _store_idempotent(s, oid, endpoint, idempotency_key, fingerprint, 201, body)
        s.commit()
    except IntegrityError:
        s.rollback()
        # A racing retry with the same key may have won; replay its result
        # instead of reporting a conflict the client did not cause.
        replay = _idempotent_replay(s, oid, endpoint, idempotency_key, fingerprint)
        if replay is not None:
            return replay
        raise HTTPException(409, "A charge already exists for this student and month") from None
    return body


@app.post("/api/v1/charges/{id}/payments", status_code=201, dependencies=[Depends(csrf)])
def pay(
    id: int,
    d: PaymentIn,
    oid=Depends(org),
    s=Depends(db),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    endpoint = f"POST /api/v1/charges/{id}/payments"
    fingerprint = _fingerprint(d.model_dump())
    own(s, Charge, id, oid)
    # Replay check before the overpayment guard: retrying the payment that
    # settled a charge must return the original 201, not 'exceeds due'.
    replay = _idempotent_replay(s, oid, endpoint, idempotency_key, fingerprint)
    if replay is not None:
        return replay
    charge = s.scalar(select(Charge).where(Charge.id == id).with_for_update())
    cents = int(d.amount * 100)
    already_paid = paid_total(s, id)
    if already_paid + cents > charge.amount_cents:
        raise HTTPException(409, "Payment exceeds the amount due")
    payment = Payment(org_id=oid, charge_id=id, amount_cents=cents, method=d.method)
    try:
        s.add(payment)
        s.flush()
        body = {**payment.dict(), "paid_at": payment.paid_at.isoformat()}
        _emit(
            s, oid, "payment.recorded", "payment", payment.id,
            {"payment_id": payment.id, "charge_id": id, "amount_cents": cents, "method": d.method},
        )
        if already_paid + cents == charge.amount_cents:
            _emit(
                s, oid, "charge.paid_in_full", "charge", id,
                {"charge_id": id, "amount_cents": charge.amount_cents},
            )
        _store_idempotent(s, oid, endpoint, idempotency_key, fingerprint, 201, body)
        s.commit()
    except IntegrityError:
        s.rollback()
        replay = _idempotent_replay(s, oid, endpoint, idempotency_key, fingerprint)
        if replay is not None:
            return replay
        raise HTTPException(409, "Payment conflict; retry with the same Idempotency-Key") from None
    return body


@app.get("/api/v1/finance/summary")
def summary(
    month: Annotated[str, Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")], oid=Depends(org), s=Depends(db)
):
    """Expected and received as two scalar subqueries in one round trip.

    A plain JOIN would repeat each charge amount once per payment and
    double-count the expected total, so the aggregates stay separate.
    """
    expected_q = (
        select(func.coalesce(func.sum(Charge.amount_cents), 0))
        .where(Charge.org_id == oid, Charge.period == month)
        .scalar_subquery()
    )
    received_q = (
        select(func.coalesce(func.sum(Payment.amount_cents), 0))
        .join(Charge, Payment.charge_id == Charge.id)
        .where(Charge.org_id == oid, Charge.period == month)
        .scalar_subquery()
    )
    expected, received = s.execute(select(expected_q, received_q)).one()
    return {
        "expected_cents": int(expected),
        "received_cents": int(received),
        "pending_cents": int(expected) - int(received),
    }


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True))
