import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import ForeignKey, Index, Text, UniqueConstraint, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

URL = os.getenv("DATABASE_URL", "sqlite:///./musicdesk.db")
_is_sqlite = URL.startswith("sqlite")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError(f"{name} must be an integer, got {raw!r}") from None
    if value < 0:
        raise RuntimeError(f"{name} must be >= 0, got {value}")
    return value


# Connection pool (PostgreSQL only; SQLite keeps its single-writer file
# semantics). Defaults suit one small instance: 5 pooled + 10 overflow
# connections, wait up to 30 s for a free one instead of failing fast under
# a burst, recycle after 30 min so managed-Postgres failovers and idle
# timeouts do not leave dead sockets in the pool. When several app
# instances run, total connections = instances x (pool + overflow) — that
# product, not one instance's pool, is what must fit the database limit;
# a pooler (PgBouncer / managed equivalent) is the next step, see
# docs/SCALING.md. Override via DB_POOL_SIZE, DB_MAX_OVERFLOW,
# DB_POOL_TIMEOUT, DB_POOL_RECYCLE.
_pool_kwargs = (
    {}
    if _is_sqlite
    else {
        "pool_size": _env_int("DB_POOL_SIZE", 5),
        "max_overflow": _env_int("DB_MAX_OVERFLOW", 10),
        "pool_timeout": _env_int("DB_POOL_TIMEOUT", 30),
        "pool_recycle": _env_int("DB_POOL_RECYCLE", 1800),
    }
)
engine = create_engine(
    URL,
    connect_args={"check_same_thread": False} if _is_sqlite else {},
    pool_pre_ping=not _is_sqlite,
    **_pool_kwargs,
)


@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_connection, _record):
    """WAL lets readers run during a write; busy_timeout avoids spurious locks."""
    if not _is_sqlite:
        return
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


Session = sessionmaker(engine, expire_on_commit=False)


def now():
    """School-local wall time, no tzinfo (keeps 'Tuesday 17:00' across DST)."""
    return datetime.now(ZoneInfo("Europe/Madrid")).replace(tzinfo=None)


class Base(DeclarativeBase):
    def dict(self):
        return {c.name: getattr(self, c.name) for c in self.__table__.columns}


class User(Base):  # MVP scope: one user = one organisation (one teacher)
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(unique=True)
    password_hash: Mapped[str]


class Token(Base):
    __tablename__ = "sessions"
    __table_args__ = (Index("ix_sessions_user_expires", "user_id", "expires_at"),)
    token_hash: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    expires_at: Mapped[datetime]


class Owned:
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)


class Student(Owned, Base):
    __tablename__ = "students"
    __table_args__ = (Index("ix_students_org_active_name", "org_id", "active", "name"),)
    name: Mapped[str]
    instrument: Mapped[str]
    phone: Mapped[str] = mapped_column(default="")
    active: Mapped[bool] = mapped_column(default=True)


class Lesson(Owned, Base):
    __tablename__ = "lessons"
    __table_args__ = (
        Index("ix_lessons_org_starts", "org_id", "starts_at"),
        Index("ix_lessons_org_status_window", "org_id", "status", "starts_at", "ends_at"),
        Index("ix_lessons_student_starts", "student_id", "starts_at"),
    )
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"))
    starts_at: Mapped[datetime]
    ends_at: Mapped[datetime]
    status: Mapped[str] = mapped_column(default="scheduled")
    original_id: Mapped[int | None] = mapped_column(ForeignKey("lessons.id"))


class Credit(Owned, Base):
    __tablename__ = "makeup_credits"
    __table_args__ = (Index("ix_credits_org_open_expiry", "org_id", "used_by_lesson_id", "expires_at"),)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"))
    source_lesson_id: Mapped[int] = mapped_column(ForeignKey("lessons.id"), unique=True)
    expires_at: Mapped[datetime]
    used_by_lesson_id: Mapped[int | None] = mapped_column(ForeignKey("lessons.id"))


class Charge(Owned, Base):
    __tablename__ = "charges"
    __table_args__ = (
        UniqueConstraint("student_id", "period"),
        Index("ix_charges_org_period", "org_id", "period"),
        Index("ix_charges_org_due", "org_id", "due_date"),
    )
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"))
    period: Mapped[str]
    amount_cents: Mapped[int]
    due_date: Mapped[date]


class Payment(Owned, Base):
    __tablename__ = "payments"
    __table_args__ = (Index("ix_payments_charge", "charge_id"),)
    charge_id: Mapped[int] = mapped_column(ForeignKey("charges.id"))
    amount_cents: Mapped[int]
    paid_at: Mapped[datetime] = mapped_column(default=now)
    method: Mapped[str]


class IdempotencyRecord(Base):
    """Stored result of a write that carried an Idempotency-Key.

    A client retrying after a timeout replays the same key and gets the
    original response instead of creating a second charge/payment. The
    unique constraint is the real guard under concurrency: two racing
    retries cannot both insert. Records are kept indefinitely at MVP scale
    (one small row per keyed write); a retention sweep (e.g. delete after
    24-48 h, past any sane retry window) is the documented next step.
    """

    __tablename__ = "idempotency_records"
    __table_args__ = (
        UniqueConstraint("org_id", "endpoint", "key"),
        Index("ix_idempotency_created", "created_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    endpoint: Mapped[str] = mapped_column(index=True)
    key: Mapped[str]
    request_hash: Mapped[str]
    status_code: Mapped[int]
    response_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=now)


class OutboxEvent(Base):
    """Transactional outbox row, written in the same transaction as the
    business change it describes (charge created, payment recorded).

    That atomicity is the point: the event exists if and only if the change
    committed, so a crash can never leave a payment without its downstream
    notification, nor a notification for a rolled-back payment. The worker
    (app/worker.py) delivers at-least-once; consumers dedupe by event id.
    Payloads carry ids and amounts only — no student names or contact data.
    """

    __tablename__ = "outbox_events"
    __table_args__ = (
        Index("ix_outbox_status_next", "status", "next_attempt_at"),
        Index("ix_outbox_org_created", "org_id", "created_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    event_type: Mapped[str] = mapped_column(index=True)
    aggregate_type: Mapped[str]
    aggregate_id: Mapped[int]
    payload_json: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(default="pending", index=True)  # pending | done | dead
    attempts: Mapped[int] = mapped_column(default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(default=now)
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(default=now)
    processed_at: Mapped[datetime | None]
