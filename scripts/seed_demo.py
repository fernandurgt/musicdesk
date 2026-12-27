"""Create a simulated demo account for screenshots and evaluation.

Usage (from the project root):
    python scripts/seed_demo.py

Creates demo@musicdesk.example / demo-password-123 with invented students,
lessons and charges. All data is simulated. Refuses to run twice against the
same database (the demo email already exists). Never run against a database
holding real student data.
"""

import os
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DATABASE_URL", "sqlite:///./musicdesk.db")

from argon2 import PasswordHasher  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.db import Base, Charge, Lesson, Payment, Session, Student, User, engine, now  # noqa: E402

Base.metadata.create_all(engine)
DEMO_EMAIL = "demo@musicdesk.example"
DEMO_PASSWORD = "demo-password-123"  # simulated demo only, printed on purpose

with Session() as s:
    if s.scalar(select(User).where(User.email == DEMO_EMAIL)):
        print("Demo account already exists; nothing changed.")
        raise SystemExit(0)
    user = User(email=DEMO_EMAIL, password_hash=PasswordHasher().hash(DEMO_PASSWORD))
    s.add(user)
    s.flush()
    roster = [
        ("Lucía Ferrer (demo)", "Piano"),
        ("Marc Vidal (demo)", "Guitar"),
        ("Aitana Ruiz (demo)", "Violin"),
        ("Pol Serra (demo)", "Piano"),
        ("Nora Campos (demo)", "Cello"),
        ("Júlia Roca (demo)", "Flute"),
    ]
    students = [Student(org_id=user.id, name=n, instrument=i) for n, i in roster]
    s.add_all(students)
    s.flush()
    monday = (now() + timedelta(days=(7 - now().weekday()) % 7 or 7)).replace(
        hour=16, minute=0, second=0, microsecond=0
    )
    for i, student in enumerate(students):
        for week in range(4):
            start = monday + timedelta(days=i % 3, weeks=week, hours=i // 3)
            s.add(
                Lesson(
                    org_id=user.id,
                    student_id=student.id,
                    starts_at=start,
                    ends_at=start + timedelta(minutes=60),
                )
            )
    period = now().strftime("%Y-%m")
    for i, student in enumerate(students):
        charge = Charge(
            org_id=user.id,
            student_id=student.id,
            period=period,
            amount_cents=9000,
            due_date=now().date() + timedelta(days=5),
        )
        s.add(charge)
        s.flush()
        if i % 2 == 0:
            s.add(Payment(org_id=user.id, charge_id=charge.id, amount_cents=9000, method="bizum"))
    s.commit()
print(f"Simulated demo ready: {DEMO_EMAIL} / {DEMO_PASSWORD}")
print("Open http://localhost:8000 and sign in. All names and amounts are invented.")
