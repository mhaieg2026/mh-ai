"""Scheduled tasks: created now, started by a tick when they fall due."""

import sys
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session as OrmSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import main as main_module  # noqa: E402
from app.db import get_engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Schedule  # noqa: E402

client = TestClient(app)


def bearer(name="sched"):
    r = client.post("/api/auth/device", json={"device": f"pytest-{name}"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def make_due(schedule_id):
    db = OrmSession(get_engine())
    try:
        db.execute(update(Schedule).where(Schedule.id == schedule_id).values(next_run_at=1))
        db.commit()
    finally:
        db.close()


def test_a_schedule_needs_a_time_and_a_goal():
    headers = bearer()
    assert client.post("/api/schedules", json={"goal": "هات أخبار"}, headers=headers).status_code == 400
    short = client.post(
        "/api/schedules", json={"goal": "هات أخبار", "in_minutes": 1}, headers=headers
    )
    assert short.status_code == 400
    assert "دقيقة" in short.json()["detail"]


def test_a_schedule_is_listed_and_can_be_canceled():
    headers = bearer("list")
    created = client.post(
        "/api/schedules",
        json={"goal": "لخّصلي أخبار التقنية", "every_minutes": 60},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    assert created.json()["every_minutes"] == 60

    listed = client.get("/api/schedules", headers=headers).json()["schedules"]
    assert [row["id"] for row in listed] == [sid]

    assert client.delete(f"/api/schedules/{sid}", headers=headers).status_code == 200
    assert client.get("/api/schedules", headers=headers).json()["schedules"] == []


def test_a_due_schedule_starts_a_task_on_the_tick(monkeypatch):
    async def fake_reply(text, history=None, extra=None, system=None):
        return "خلصت المهمة المجدولة.", "fake"

    from app import ai

    monkeypatch.setattr(main_module, "generate_reply", fake_reply)
    monkeypatch.setattr(ai, "decide", lambda **kw: ai.ModelDecision(text="تم"))

    headers = bearer("tick")
    created = client.post(
        "/api/schedules", json={"goal": "هاتلي أخبار النهاردة", "in_minutes": 5}, headers=headers
    )
    sid = created.json()["id"]

    # Not due yet: the tick starts nothing.
    assert client.post("/api/tick", headers=headers).json()["ran"] == []

    make_due(sid)
    ran = client.post("/api/tick", headers=headers).json()
    assert len(ran["ran"]) == 1

    tasks = client.get("/api/tasks?limit=5", headers=headers).json()["tasks"]
    assert any("أخبار النهاردة" in t["goal"] for t in tasks)

    # A one-shot schedule does not fire twice.
    assert client.post("/api/tick", headers=headers).json()["ran"] == []


def test_the_tick_needs_a_token_or_the_key():
    assert client.post("/api/tick").status_code == 401
