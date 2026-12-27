"""Transactional-outbox worker: delivers events written by the API.

Run it next to the API (same DATABASE_URL):

    python -m app.worker            # poll forever, 5 s interval
    python -m app.worker --once     # drain what is due now, then exit

Delivery semantics are at-least-once: the sink write happens before the
event is marked done, so a crash in between redelivers the event. Any real
consumer must dedupe by event id — that is the standard outbox contract,
and it is why event ids are stable.

The default sink appends one JSON line per event to a local file
(OUTBOX_SINK_FILE, default ./outbox-sink.log). It is deliberately labelled
a local sink: no email or webhook is sent, and nothing here pretends
otherwise. Swapping in a real sender means replacing ``deliver`` — the
claim/retry/dead-letter machinery around it stays.

Retries use exponential backoff (OUTBOX_BACKOFF_SECONDS base, default 30,
doubling per attempt, capped at 1 h) and give up after
OUTBOX_MAX_ATTEMPTS (default 5), leaving the row in status 'dead' with the
last error recorded for inspection instead of retrying forever.

On PostgreSQL rows are claimed with SELECT ... FOR UPDATE SKIP LOCKED, so
several workers can run safely; on SQLite the file write lock serialises
them, which is fine at single-instance scale.
"""

import argparse
import json
import os
import time
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from .db import Base, OutboxEvent, Session, engine, now
from .observability import configure_logging, logger

MAX_BACKOFF_SECONDS = 3600


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        raise RuntimeError(f"{name} must be an integer") from None


def deliver(event: OutboxEvent, sink_path: Path) -> None:
    """Default sink: append the event as one JSON line to a local file."""
    line = {
        "event_id": event.id,
        "event_type": event.event_type,
        "org_id": event.org_id,
        "aggregate_type": event.aggregate_type,
        "aggregate_id": event.aggregate_id,
        "payload": json.loads(event.payload_json),
        "created_at": event.created_at.isoformat(),
        "delivered_at": now().isoformat(),
        "sink": "local-file (no email/webhook sent)",
    }
    with sink_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False) + "\n")


def process_once(
    session_factory=Session,
    sink=None,
    *,
    batch: int = 50,
    max_attempts: int | None = None,
    backoff_base: int | None = None,
) -> dict:
    """Deliver every due pending event once; return outcome counts.

    ``sink`` is injectable for tests: a callable taking the OutboxEvent and
    raising on failure. Each event is committed individually so one failure
    never rolls back deliveries that already reached the sink.
    """
    max_attempts = _env_int("OUTBOX_MAX_ATTEMPTS", 5) if max_attempts is None else max_attempts
    backoff_base = _env_int("OUTBOX_BACKOFF_SECONDS", 30) if backoff_base is None else backoff_base
    if sink is None:
        sink_path = Path(os.getenv("OUTBOX_SINK_FILE", "./outbox-sink.log"))
        sink = lambda event: deliver(event, sink_path)  # noqa: E731

    counts = {"done": 0, "retried": 0, "dead": 0}
    with session_factory() as s:
        query = (
            select(OutboxEvent.id)
            .where(OutboxEvent.status == "pending", OutboxEvent.next_attempt_at <= now())
            .order_by(OutboxEvent.id)
            .limit(batch)
        )
        if s.bind is not None and s.bind.dialect.name == "postgresql":
            query = query.with_for_update(skip_locked=True)
        due_ids = list(s.scalars(query))
        s.rollback()  # release the claim snapshot; rows are re-read per event

    for event_id in due_ids:
        with session_factory() as s:
            # Re-read under a row lock (PostgreSQL): a second worker either
            # skips a locked row or sees it already done, never double-claims
            # it in the same instant. Delivery is still at-least-once across
            # crashes, hence dedupe by event id on the consumer side.
            query = select(OutboxEvent).where(
                OutboxEvent.id == event_id, OutboxEvent.status == "pending"
            )
            if s.bind is not None and s.bind.dialect.name == "postgresql":
                query = query.with_for_update(skip_locked=True)
            event = s.scalar(query)
            if event is None:
                s.rollback()
                continue
            try:
                sink(event)
            except Exception as exc:  # noqa: BLE001 - any sink failure is retryable
                event.attempts += 1
                event.last_error = f"{type(exc).__name__}: {exc}"[:500]
                if event.attempts >= max_attempts:
                    event.status = "dead"
                    counts["dead"] += 1
                    logger.error(
                        "outbox event dead-lettered",
                        extra={"fields": {"event_id": event.id, "event_type": event.event_type,
                                          "attempts": event.attempts}},
                    )
                else:
                    delay = min(backoff_base * 2 ** (event.attempts - 1), MAX_BACKOFF_SECONDS)
                    event.next_attempt_at = now() + timedelta(seconds=delay)
                    counts["retried"] += 1
                    logger.warning(
                        "outbox delivery failed; will retry",
                        extra={"fields": {"event_id": event.id, "event_type": event.event_type,
                                          "attempts": event.attempts, "retry_in_seconds": delay}},
                    )
            else:
                event.status = "done"
                event.processed_at = now()
                event.last_error = ""
                counts["done"] += 1
                logger.info(
                    "outbox event delivered",
                    extra={"fields": {"event_id": event.id, "event_type": event.event_type}},
                )
            s.commit()
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="MusicDesk outbox worker")
    parser.add_argument("--once", action="store_true", help="drain due events once and exit")
    parser.add_argument("--interval", type=float, default=5.0, help="poll interval seconds (default 5)")
    args = parser.parse_args()

    configure_logging()
    Base.metadata.create_all(engine)
    logger.info("outbox worker started", extra={"fields": {"once": args.once}})
    while True:
        counts = process_once()
        if any(counts.values()):
            logger.info("outbox batch processed", extra={"fields": counts})
        if args.once:
            print(json.dumps(counts))
            return
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            logger.info("outbox worker stopped")
            return


if __name__ == "__main__":
    main()
