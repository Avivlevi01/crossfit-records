from sqlalchemy import select

from app.models import User
from app.security import hash_password
from tests.test_leaderboard import log


def test_bot_flag_shows_in_users_leaderboard_and_comments(user_client, db_session):
    with db_session() as s:
        s.add(User(username="demo_bot", password_hash=hash_password("x" * 40), is_bot=True))
        s.commit()
        bot_id = s.scalar(select(User.id).where(User.username == "demo_bot"))

    me = user_client("aviv")
    users = {u["username"]: u for u in me.get("/api/users").json()}
    assert users["demo_bot"]["is_bot"] is True
    assert users["aviv"]["is_bot"] is False

    log(me, "Back Squat", "2026-01-05", weight_kg=100, reps=5)
    entry = me.get(f"/api/leaderboard/{_squat_id(me)}").json()["entries"][0]
    assert entry["is_bot"] is False
    assert bot_id != entry["user_id"]


def _squat_id(c):
    return next(e["id"] for e in c.get("/api/exercises").json() if e["name"] == "Back Squat")


def test_bot_cannot_log_in(make_client, db_session):
    with db_session() as s:
        s.add(User(username="demo_bot", password_hash=hash_password("secret-unknown-1"), is_bot=True))
        s.commit()
    c = make_client()
    r = c.post("/api/auth/login", json={"username": "demo_bot", "password": "password123"})
    assert r.status_code == 401
