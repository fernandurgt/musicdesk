"""Observability primitives: request ids, structured logs, Prometheus metrics.

Design choices, stated plainly:
- Logs are one JSON object per line on stdout (12-factor style) so any log
  collector can ingest them without parsing free text. They carry the
  request id, method, route *template*, status and duration — never the
  query string, body, email, IP or cookie, so no PII or secrets land in logs.
- Metrics use the official prometheus-client with a private registry.
  Labels are method + route template + status only: bounded cardinality by
  construction (raw paths with ids would explode the time-series count).
- Metrics are per-process. With one worker that is the whole service; a
  multi-worker deployment scrapes each instance or uses a push/aggregation
  setup — see docs/SCALING.md.
"""

import contextvars
import json
import logging
import os
import re
import sys
import uuid
from datetime import UTC, datetime

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

REQUEST_ID_HEADER = "X-Request-ID"
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

logger = logging.getLogger("musicdesk")


class JsonLogFormatter(logging.Formatter):
    """Render a log record as a single JSON line.

    Structured fields are attached by callers via ``extra={"fields": {...}}``
    and merged at the top level; the current request id is always included.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": request_id_var.get(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            payload.update(fields)
        if record.exc_info:
            payload["exc_type"] = record.exc_info[0].__name__ if record.exc_info[0] else "Exception"
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging() -> None:
    """Idempotent stdout JSON logging; level via LOG_LEVEL (default INFO)."""
    if getattr(configure_logging, "_done", False):
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    # Uvicorn's own loggers propagate to root, so access/error lines get the
    # same JSON shape instead of a second, incompatible format.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).handlers = []
        logging.getLogger(name).propagate = True
    configure_logging._done = True


def new_request_id(incoming: str | None) -> str:
    """Echo a sane client/proxy request id, otherwise mint one.

    An upstream load balancer's id is worth keeping for cross-service
    correlation, but unbounded or control-character values are not echoed
    back into headers and logs.
    """
    if incoming and _SAFE_REQUEST_ID.match(incoming):
        return incoming
    return uuid.uuid4().hex


REGISTRY = CollectorRegistry()
HTTP_REQUESTS = Counter(
    "musicdesk_http_requests_total",
    "HTTP requests by method, route template and status",
    ["method", "route", "status"],
    registry=REGISTRY,
)
HTTP_DURATION = Histogram(
    "musicdesk_http_request_duration_seconds",
    "HTTP request duration in seconds by method and route template",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
    registry=REGISTRY,
)
OUTBOX_PENDING = Gauge(
    "musicdesk_outbox_pending_events",
    "Transactional outbox events waiting to be processed (set at scrape time)",
    registry=REGISTRY,
)
OUTBOX_DEAD = Gauge(
    "musicdesk_outbox_dead_events",
    "Transactional outbox events that exhausted retries (set at scrape time)",
    registry=REGISTRY,
)


def route_template(scope: dict) -> str:
    """The matched route's template (e.g. /api/v1/charges/{id}/payments).

    Falls back to a single 'unmatched' bucket so 404 scans and static files
    cannot create unbounded label values.
    """
    route = scope.get("route")
    path = getattr(route, "path", None)
    if not path or path.startswith("/{"):
        return "unmatched"
    return path


def record_http(method: str, route: str, status: int, duration_seconds: float) -> None:
    HTTP_REQUESTS.labels(method=method, route=route, status=str(status)).inc()
    HTTP_DURATION.labels(method=method, route=route).observe(duration_seconds)


def render_metrics() -> tuple[bytes, str]:
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
