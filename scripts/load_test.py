"""Reproducible local load test (standard library only, no new dependency).

Usage, against a locally running server with the demo seed loaded:

    python scripts/seed_demo.py
    uvicorn app.main:app --port 8000        # separate terminal
    python scripts/load_test.py --concurrency 20 --requests 1000

It logs in once with the simulated demo account, then hammers a read mix
(charges page, students, lessons, finance summary, health) from N threads
and reports throughput plus p50/p95/p99 latency and the error count.

Read the numbers honestly: this measures one laptop-class machine, one
uvicorn worker and SQLite, over loopback. It is a regression yardstick and
a saturation finder (raise --concurrency until p95 bends), not a
production capacity claim. Write-path load against PostgreSQL is the
documented next step in docs/SCALING.md.
"""

import argparse
import http.client
import json
import statistics
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date

PATHS = [
    "/api/v1/charges?limit=100",
    "/api/v1/students?limit=100",
    "/api/v1/lessons?limit=100",
    f"/api/v1/finance/summary?month={date.today():%Y-%m}",
    "/healthz",
]


def login(host: str, port: int, email: str, password: str) -> str:
    conn = http.client.HTTPConnection(host, port, timeout=10)
    body = json.dumps({"email": email, "password": password})
    conn.request(
        "POST", "/api/v1/auth/login", body=body,
        headers={"Content-Type": "application/json", "X-CSRF": "1"},
    )
    response = conn.getresponse()
    response.read()
    cookie = response.getheader("Set-Cookie", "")
    conn.close()
    if response.status != 200 or "session=" not in cookie:
        raise SystemExit(f"login failed: HTTP {response.status} (is the demo seed loaded?)")
    return cookie.split(";", 1)[0]


def one_request(host: str, port: int, path: str, cookie: str) -> tuple[float, int]:
    started = time.perf_counter()
    try:
        conn = http.client.HTTPConnection(host, port, timeout=30)
        conn.request("GET", path, headers={"Cookie": cookie})
        response = conn.getresponse()
        response.read()
        conn.close()
        return (time.perf_counter() - started) * 1000, response.status
    except OSError:
        return (time.perf_counter() - started) * 1000, 0


def percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1, max(0, round(pct / 100 * len(sorted_values)) - 1))
    return sorted_values[index]


def main() -> None:
    parser = argparse.ArgumentParser(description="MusicDesk local load test")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--email", default="demo@musicdesk.example")
    parser.add_argument("--password", default="demo-password-123")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON only")
    args = parser.parse_args()

    parsed = urllib.parse.urlparse(args.base_url)
    host, port = parsed.hostname or "127.0.0.1", parsed.port or 80
    cookie = login(host, port, args.email, args.password)

    # Warm-up: JIT-less Python still pays import/connection costs on the
    # first requests; keep them out of the measurement.
    for i in range(20):
        one_request(host, port, PATHS[i % len(PATHS)], cookie)

    latencies: list[float] = []
    statuses: list[int] = []
    lock = threading.Lock()

    def task(i: int) -> None:
        ms, status = one_request(host, port, PATHS[i % len(PATHS)], cookie)
        with lock:
            latencies.append(ms)
            statuses.append(status)

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        list(pool.map(task, range(args.requests)))
    wall = time.perf_counter() - started

    latencies.sort()
    errors = sum(1 for s in statuses if s != 200)
    result = {
        "requests": args.requests,
        "concurrency": args.concurrency,
        "wall_seconds": round(wall, 2),
        "throughput_rps": round(args.requests / wall, 1),
        "p50_ms": round(percentile(latencies, 50), 1),
        "p95_ms": round(percentile(latencies, 95), 1),
        "p99_ms": round(percentile(latencies, 99), 1),
        "mean_ms": round(statistics.fmean(latencies), 1),
        "max_ms": round(latencies[-1], 1) if latencies else 0,
        "errors": errors,
        "mix": PATHS,
        "note": "local loopback, single uvicorn worker, SQLite demo seed; not production capacity",
    }
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"requests={result['requests']} concurrency={result['concurrency']} "
              f"wall={result['wall_seconds']}s throughput={result['throughput_rps']} req/s")
        print(f"p50={result['p50_ms']} ms  p95={result['p95_ms']} ms  p99={result['p99_ms']} ms  "
              f"mean={result['mean_ms']} ms  max={result['max_ms']} ms  errors={errors}")
        print(result["note"])


if __name__ == "__main__":
    main()
