"""Create demo "bot" users with realistic records and comments, so the app looks like a small community.

Bots are normal rows in `users` with is_bot = true. They show a BOT tag in the app and can never log in
(their password is random and thrown away). Safe to run again: bots that already exist are skipped.

Run inside the app container (it has the database settings):
    docker compose exec app python scripts/seed_bots.py            # add the 14 bots
    docker compose exec app python scripts/seed_bots.py --remove   # delete all bots and their data

Refuses to touch a database that is not the local docker one, unless --allow-remote is given.
"""

import argparse
import random
import secrets
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.engine import make_url

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.models import Comment, Exercise, ExerciseKind, Record, User  # noqa: E402
from app.security import hash_password  # noqa: E402

LOCAL_HOSTS = {"db", "localhost", "127.0.0.1", "::1"}

# What an average recreational athlete logs. A bot's `level` scales it (weights x level, times / level).
# name: (weight_kg, reps) | reps | seconds | (distance_m, seconds)
BASE = {
    "Back Squat": (100, 5), "Front Squat": (80, 5), "Deadlift": (130, 5), "Bench Press": (80, 5),
    "Shoulder Press": (50, 5), "Push Press": (65, 5), "Clean": (75, 3), "Power Clean": (70, 3),
    "Clean & Jerk": (70, 2), "Snatch": (55, 2), "Thruster": (55, 5),
    "Pull-ups": 10, "Muscle-ups": 3, "Handstand Push-ups": 6, "Toes to Bar": 12,
    "Fran": 330, "Grace": 240, "Helen": 660, "Karen": 600, "Murph": 3300,
    "Run 400 m": 105, "Run 1 km": 285, "Run 5 km": 1560, "Row 500 m": 150, "Row 2000 m": 510,
    "Run (any distance)": (6000, 1980),
    "Hyrox SkiErg 1 km": 285, "Hyrox Row 1 km": 270, "Hyrox Wall Balls": 330, "Hyrox Full Race": 5400,
}

# username, level, favourite exercises (they log these most)
BOTS = [
    ("Dana_Lifter", 1.25, ["Back Squat", "Deadlift", "Bench Press", "Front Squat", "Shoulder Press"]),
    ("noa.runs", 1.15, ["Run 5 km", "Run 1 km", "Run 400 m", "Run (any distance)", "Row 2000 m"]),
    ("Tomer_WOD", 1.0, ["Fran", "Grace", "Helen", "Karen", "Thruster"]),
    ("Yael-K", 0.65, ["Back Squat", "Pull-ups", "Run 1 km", "Deadlift"]),
    ("Hyrox_Ido", 1.1, [
        "Hyrox SkiErg 1 km", "Hyrox Row 1 km", "Hyrox Wall Balls", "Hyrox Full Race", "Run 5 km",
    ]),
    ("Maya_Gym", 1.05, ["Pull-ups", "Muscle-ups", "Handstand Push-ups", "Toes to Bar", "Fran"]),
    ("Omer_Beast", 1.45, ["Back Squat", "Deadlift", "Clean & Jerk", "Snatch", "Murph", "Pull-ups"]),
    ("Shir_Oly", 0.95, ["Snatch", "Clean & Jerk", "Power Clean", "Clean", "Front Squat"]),
    ("Eli_Rows", 1.0, ["Row 500 m", "Row 2000 m", "Hyrox Row 1 km", "Run 1 km", "Pull-ups"]),
    ("Lior.fit", 0.8, ["Back Squat", "Shoulder Press", "Toes to Bar", "Karen", "Run 5 km"]),
    ("Gal_Murph", 1.2, ["Murph", "Pull-ups", "Run 5 km", "Helen", "Thruster"]),
    ("Roni_Press", 1.1, ["Bench Press", "Shoulder Press", "Push Press", "Deadlift", "Handstand Push-ups"]),
    ("Avi_Newbie", 0.55, ["Back Squat", "Run 1 km", "Pull-ups", "Thruster"]),
    ("Tal_Engine", 1.3, ["Run 5 km", "Row 2000 m", "Hyrox Full Race", "Run (any distance)", "Fran"]),
]

COMMENTS = [
    "Nice one! 💪", "Strong PR! 🔥", "Beast mode.", "Smooth, well done.", "That's a big jump!",
    "Respect 👏", "Crushed it.", "Clean reps, nice work.", "Let's go! Next one is heavier.",
    "Inspiring, keep it up.", "How did the last rep feel?", "Solid session!",
]


def _values(rng: random.Random, name: str, kind: str, level: float, progress: float) -> dict:
    """One record's numbers. progress goes 0 -> 1 over the history; early records are a bit weaker."""
    shape = 1 - 0.14 * (1 - progress) + rng.uniform(-0.02, 0.02)  # 86% .. 100% of the current best
    base = BASE[name]
    if kind == ExerciseKind.WEIGHT_REPS.value:
        w, r = base
        weight = max(10.0, round(w * level * shape / 2.5) * 2.5)
        return {"weight_kg": Decimal(str(weight)), "reps": max(1, r + rng.choice([-1, 0, 0, 1]))}
    if kind == ExerciseKind.REPS_ONLY.value:
        return {"reps": max(1, round(base * level * shape))}
    if kind == ExerciseKind.TIME.value:
        return {"time_seconds": Decimal(str(round(base / level / shape + rng.uniform(-2, 2), 1)))}
    dist, secs = base  # distance_time
    return {"distance_m": dist, "time_seconds": Decimal(str(round(secs / level / shape, 1)))}


def add_bots(db, rng: random.Random) -> None:
    exercises = {e.name: e for e in db.scalars(select(Exercise))}
    today = datetime.now(UTC).date()
    created: list[User] = []
    for username, level, favourites in BOTS:
        existing = db.scalar(select(User).where(func.lower(User.username) == username.lower()))
        if existing is not None:
            note = "" if existing.is_bot else " (REAL USER, left alone)"
            print(f"skip   {username}: already exists{note}")
            continue
        bot = User(username=username, password_hash=hash_password(secrets.token_urlsafe(32)), is_bot=True)
        db.add(bot)
        db.flush()
        n_records = 0
        for name in favourites:
            ex = exercises.get(name)
            if ex is None:
                print(f"       missing exercise {name!r}, skipped")
                continue
            entries = rng.randint(4, 7)
            days = sorted(rng.sample(range(2, 120), entries), reverse=True)  # oldest first
            for i, ago in enumerate(days):
                db.add(Record(
                    user_id=bot.id, exercise_id=ex.id,
                    performed_on=today - timedelta(days=ago),
                    **_values(rng, name, ex.kind, level, i / max(1, entries - 1)),
                ))
                n_records += 1
        created.append(bot)
        print(f"added  {username}: level {level}, {n_records} records")
    db.flush()

    # Comments: bots cheer on each other's records (never on real users' data).
    bot_ids = [b.id for b in db.scalars(select(User).where(User.is_bot))]
    if len(bot_ids) > 1 and created:
        new_ids = {b.id for b in created}
        records = list(db.scalars(select(Record).where(Record.user_id.in_(new_ids))))
        for rec in rng.sample(records, min(len(records), 3 * len(created))):
            author = rng.choice([i for i in bot_ids if i != rec.user_id])
            day = datetime.combine(rec.performed_on, datetime.min.time(), UTC)
            when = day + timedelta(hours=rng.randint(2, 20))
            db.add(Comment(record_id=rec.id, author_id=author, body=rng.choice(COMMENTS), created_at=when))
    db.commit()


def remove_bots(db) -> None:
    bots = list(db.scalars(select(User).where(User.is_bot)))
    for b in bots:
        db.delete(b)  # records and the bot's own comments go with it (ON DELETE CASCADE)
    db.commit()
    print(f"removed {len(bots)} bots (and their records and comments)")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--remove", action="store_true", help="delete every bot and its data")
    p.add_argument("--allow-remote", action="store_true", help="allow a non-local database")
    args = p.parse_args()

    host = make_url(settings.database_url).host
    if host not in LOCAL_HOSTS and not args.allow_remote:
        sys.exit(f"Refusing: database host {host!r} is not local. Use --allow-remote if you mean it.")
    with SessionLocal() as db:
        if args.remove:
            remove_bots(db)
        else:
            add_bots(db, random.Random(2026))  # fixed seed: the same demo data every time
            total = db.scalar(select(func.count()).select_from(User))
            print(f"done. users in the database: {total}")


if __name__ == "__main__":
    main()
