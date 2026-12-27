"""Reproducible local benchmark. Seeds a throwaway SQLite DB, then times API reads.

Usage: python scripts/benchmark.py [--students 200] [--rounds 30]
Numbers are single-machine, in-process (TestClient) timings: useful for
regression comparison, not a production capacity claim.
"""

import argparse
import os
import pathlib
import statistics
import tempfile
import time

os.environ["DATABASE_URL"] = "sqlite:///" + str(pathlib.Path(tempfile.mkdtemp()) / "bench.db")
from datetime import timedelta

from fastapi.testclient import TestClient

from app.db import Charge, Lesson, Payment, Session, Student, User, now
from app.main import app

p = argparse.ArgumentParser()
p.add_argument("--students", type=int, default=200)
p.add_argument("--rounds", type=int, default=30)
a = p.parse_args()

c = TestClient(app, headers={"X-CSRF": "1"})
r = c.post("/api/v1/auth/register", json={"email": "bench@example.com", "password": "benchmark-password"})
if r.status_code != 201:
    raise SystemExit(f"benchmark registration failed: {r.status_code}")
base = now().replace(hour=9, minute=0, second=0, microsecond=0) + timedelta(days=1)
with Session() as s:
    uid = s.query(User).first().id
    students = [Student(org_id=uid, name=f"Student {i:03d}", instrument="Piano") for i in range(a.students)]
    s.add_all(students)
    s.flush()
    lessons, charges = [], []
    for i, st in enumerate(students):
        for w in range(12):
            start = base + timedelta(days=i % 5, weeks=w, hours=(i // 5) % 8)
            lessons.append(
                Lesson(org_id=uid, student_id=st.id, starts_at=start, ends_at=start + timedelta(minutes=60))
            )
        for m in range(1, 13):
            charges.append(
                Charge(
                    org_id=uid,
                    student_id=st.id,
                    period=f"2027-{m:02d}",
                    amount_cents=8000,
                    due_date=base.date(),
                )
            )
    s.add_all(lessons + charges)
    s.flush()
    s.add_all(
        [Payment(org_id=uid, charge_id=ch.id, amount_cents=4000, method="transfer") for ch in charges[::2]]
    )
    s.commit()
print(
    f"seed: {a.students} students, {len(lessons)} lessons, "
    f"{len(charges)} charges, {len(charges) // 2} payments"
)


def bench(label, fn):
    fn()  # warm-up
    times = []
    for _ in range(a.rounds):
        t = time.perf_counter()
        r = fn()
        times.append((time.perf_counter() - t) * 1000)
        if r.status_code != 200:
            raise SystemExit(f"{label} returned {r.status_code}")
    times.sort()
    p95 = times[min(len(times) - 1, int(len(times) * 0.95))]
    print(
        f"{label:34s} p50 {statistics.median(times):7.2f} ms   "
        f"p95 {p95:7.2f} ms   ({1000 / statistics.median(times):.0f} req/s sequential)"
    )


bench("GET /students", lambda: c.get("/api/v1/students"))
bench("GET /lessons", lambda: c.get("/api/v1/lessons"))
bench("GET /charges?limit=1000", lambda: c.get("/api/v1/charges?limit=1000"))


def all_charges():
    last = None
    for offset in (0, 1000, 2000):
        last = c.get(f"/api/v1/charges?limit=1000&offset={offset}")
    return last


bench("GET /charges (all 2400, 3 pages)", all_charges)
bench("GET /finance/summary", lambda: c.get("/api/v1/finance/summary?month=2027-01"))
sid = c.get("/api/v1/students").json()[0]["id"]
start = (base + timedelta(days=400)).isoformat()
t = time.perf_counter()
r = c.post("/api/v1/lessons", json={"student_id": sid, "starts_at": start, "weeks": 52, "minutes": 45})
print(
    f"{'POST /lessons (52-week series)':34s} "
    f"{(time.perf_counter() - t) * 1000:7.2f} ms   status {r.status_code}"
)
