"""Demo data for showing off insights, measurable habits and the AI weekly review.

Creates (or reuses) the user demo / password123 and a "Wellness Reset" tracker
that started 20 days ago with realistic history: weaker Mondays, a mid-way
slump explained in day notes, count/duration habits with partial amounts.

    python seed_demo.py                     # on your machine (uses Tracker-BE/.env)
    docker compose exec backend python seed_demo.py

Safe to re-run: it replaces only the demo's "Wellness Reset" tracker.
"""
import os
import random
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(__file__))

import main  # noqa: F401,E402 - registers every model
from database import SessionLocal  # noqa: E402
from trackers.history_service import TrackerHistoryService  # noqa: E402
from trackers.models import Tracker, TrackerHabit, TrackerProgress, TrackerStatus  # noqa: E402
from users.models import User  # noqa: E402
from utils.security import hash_password  # noqa: E402

NAME = "Wellness Reset"
DAYS_AGO = 20
NOTES = {
    6: "Work deadline, stayed late. Skipped meditation.",
    7: "Still tired from yesterday. Only managed water.",
    8: "Back on track, felt good after the walk.",
    13: "Mondays are hard, slept badly.",
    17: "Great day! Did everything before lunch.",
}


def seed() -> None:
    rng = random.Random(42)
    db = SessionLocal()
    try:
        user = db.query(User).filter_by(username="demo").first()
        if not user:
            user = User(username="demo", fullname="Demo User", email="demo@example.com",
                        hashed_password=hash_password("password123"))
            db.add(user)
            db.commit()
            db.refresh(user)

        for old in db.query(Tracker).filter_by(user_id=user.id, name=NAME).all():
            db.delete(old)
        db.commit()

        today = date.today()
        start = today - timedelta(days=DAYS_AGO)
        tracker = Tracker(
            user_id=user.id, name=NAME, description="Small daily habits for energy and focus.",
            duration_days=45, start_date=start, end_date=start + timedelta(days=44),
            status=TrackerStatus.active, is_pinned=True, day_notes={str(k): v for k, v in NOTES.items()},
        )
        db.add(tracker)
        db.flush()
        habits = [
            TrackerHabit(tracker_id=tracker.id, name="Walk 30 min", position=0, kind="duration", target=30, unit="min"),
            TrackerHabit(tracker_id=tracker.id, name="Drink water", position=1, kind="count", target=8, unit="glasses"),
            TrackerHabit(tracker_id=tracker.id, name="Meditate", position=2, kind="duration", target=10, unit="min"),
            TrackerHabit(tracker_id=tracker.id, name="No phone after 10pm", position=3),
        ]
        db.add_all(habits)
        db.flush()
        walk, water, meditate, phone = habits

        rows = []
        for day in range(DAYS_AGO):                       # finished days; today left open
            weekday = (start + timedelta(days=day)).weekday()
            slump = day in (6, 7)
            monday = weekday == 0
            p = 0.45 if monday else 0.9
            if slump:
                p = 0.15

            def log(habit, value=None, done=None):
                if value is not None:
                    rows.append(TrackerProgress(tracker_id=tracker.id, day_index=day, habit_id=habit.id,
                                                value=value, completed=value >= habit.target))
                elif done:
                    rows.append(TrackerProgress(tracker_id=tracker.id, day_index=day, habit_id=habit.id, completed=True))

            log(walk, value=30 if rng.random() < p else rng.choice([0, 10, 15, 20]))
            log(water, value=8 if rng.random() < p + 0.05 or day == 7 else rng.choice([3, 4, 5, 6]))
            log(meditate, value=10 if rng.random() < p - 0.1 else rng.choice([0, 0, 5]))
            log(phone, done=rng.random() < (0.3 if monday or slump else 0.75))
            if day == 17:                                  # the great day
                for r in rows[-4:]:
                    r.completed = True
                    if r.value is not None:
                        r.value = max(r.value, {walk.id: 35, water.id: 9, meditate.id: 12}[r.habit_id])
        db.add_all(rows)
        db.commit()
        db.refresh(tracker)
        TrackerHistoryService(db).archive_completed_days(tracker)
        print(f"Seeded '{NAME}' for demo / password123 (tracker id {tracker.id}, {DAYS_AGO} days of history).")
    finally:
        db.close()


if __name__ == "__main__":
    seed()
