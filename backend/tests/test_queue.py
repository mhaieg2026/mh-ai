"""The task queue: the part that keeps working when the page is closed.

The scenario these tests protect: the user asks for a task, closes the app, and
comes back later to find the answer waiting in the same conversation. Nothing
here needs a browser, and nothing needs the process that accepted the task to
stay alive.
"""

import base64
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session as OrmSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import ai, push, queue, tasks_api  # noqa: E402
from app.agent import ModelReply  # noqa: E402
from app.db import get_engine, utc_ms  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Message, PushSubscription, Task  # noqa: E402

client = TestClient(app)

_tokens: dict[str, str] = {}


def bearer(name: str = "queue") -> dict[str, str]:
    if name not in _tokens:
        r = client.post("/api/auth/device", json={"device": f"pytest-{name}"})
        assert r.status_code == 200, r.text
        _tokens[name] = r.json()["token"]
    return {"Authorization": f"Bearer {_tokens[name]}"}


def session() -> OrmSession:
    return OrmSession(get_engine(), expire_on_commit=False)


def clear_queue() -> None:
    """Every test starts with an empty line: the claim is global, not per user."""
    db = session()
    try:
        db.execute(
            update(Task)
            .where(Task.status.in_(("queued", "planning", "running", "waiting_approval")))
            .values(
                status="canceled",
                lease_owner=None,
                lease_expires_at=None,
                finished_at=utc_ms(),
            )
        )
        db.commit()
    finally:
        db.close()


@pytest.fixture(autouse=True)
def clean_queue():
    clear_queue()
    yield
    clear_queue()


@pytest.fixture
def nobody_runs_in_the_request(monkeypatch):
    """The request only queues the task: this is the closed browser."""
    monkeypatch.setattr(tasks_api, "_submit", lambda *args, **kwargs: None)


def two_step_model():
    """One tool call, then the answer: the smallest real task."""
    state = {"n": 0}

    def decide(*, system, messages, tools, timeout_s):
        state["n"] += 1
        if state["n"] == 1:
            return ModelReply(tool_name="now", tool_args={})
        return ModelReply(text="النتيجة جاهزة: ٢٩ ديسمبر ٢٠٢٦.")

    return decide


def make_conversation(headers: dict) -> str:
    r = client.post("/api/conversations", json={"title": "مهام"}, headers=headers)
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def test_a_task_finishes_with_no_page_open(nobody_runs_in_the_request, monkeypatch):
    """Ask, close the page, come back: the answer is in the same conversation."""
    monkeypatch.setattr(ai, "decide", two_step_model())

    headers = bearer("closed-page")
    conversation_id = make_conversation(headers)
    r = client.post(
        "/api/tasks",
        json={"goal": "هات تاريخ النهاردة", "conversation_id": conversation_id},
        headers=headers,
    )
    assert r.status_code == 202, r.text
    task_id = r.json()["task_id"]

    # Nothing has run yet: the task waits in the database, not in a thread.
    waiting = client.get(f"/api/tasks/{task_id}", headers=headers).json()
    assert waiting["status"] == "queued"

    # A worker (another process, a later boot, the free cron) picks it up.
    assert queue.drain(limit=1) == [task_id]

    done = client.get(f"/api/tasks/{task_id}", headers=headers).json()
    assert done["status"] == "done", done
    assert "٢٩ ديسمبر" in done["result"]
    assert done["result_message_id"]
    assert done["unread"] is True

    # The answer is a real message in the thread that asked for it.
    thread = client.get(f"/api/conversations/{conversation_id}", headers=headers).json()
    results = [
        m for m in thread["messages"]
        if m["role"] == "assistant" and (m.get("meta") or {}).get("kind") == "task_result"
    ]
    assert len(results) == 1
    assert results[0]["meta"]["task_id"] == task_id
    assert "٢٩ ديسمبر" in results[0]["content"]

    # Reading it clears the badge, and the answer is written once, not twice.
    seen = client.post("/api/tasks/seen", json={"task_ids": [task_id]}, headers=headers)
    assert seen.status_code == 200
    assert client.get(f"/api/tasks/{task_id}", headers=headers).json()["unread"] is False
    assert queue.settle(task_id) is None
    db = session()
    try:
        rows = db.scalars(
            select(Message).where(Message.conversation_id == conversation_id)
        ).all()
        assert len([m for m in rows if m.role == "assistant"]) == 1
    finally:
        db.close()


def test_claim_hands_each_task_to_one_worker_only(nobody_runs_in_the_request):
    headers = bearer("claim")
    ids = []
    for goal in ("مهمة واحدة", "مهمة اتنين"):
        r = client.post("/api/tasks", json={"goal": goal}, headers=headers)
        assert r.status_code == 202
        ids.append(r.json()["task_id"])

    taken = queue.claim("wrk-test")
    again = queue.claim("wrk-test")
    assert taken is not None and again is not None
    assert taken[1] != again[1]
    assert {taken[1], again[1]} == set(ids)

    # Both are leased now: nothing else can take them.
    assert queue.claim("wrk-test") is None
    db = session()
    try:
        rows = db.scalars(select(Task).where(Task.id.in_(ids))).all()
        assert all(row.status == "running" for row in rows)
        assert all(row.attempts == 1 for row in rows)
    finally:
        db.close()


def test_a_dead_worker_puts_the_task_back_in_the_line(nobody_runs_in_the_request):
    headers = bearer("dead-worker")
    r = client.post("/api/tasks", json={"goal": "مهمة هتقطع"}, headers=headers)
    task_id = r.json()["task_id"]

    db = session()
    try:
        db.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(status="running", lease_owner="gone", lease_expires_at=utc_ms() - 1)
        )
        db.commit()
    finally:
        db.close()

    assert queue.requeue_stale() >= 1
    db = session()
    try:
        row = db.get(Task, task_id)
        assert row.status == "queued"
        assert row.lease_owner is None
        # Out of attempts: it stops for good instead of looping.
        row.status = "running"
        row.lease_owner = "gone"
        row.lease_expires_at = utc_ms() - 1
        row.attempts = queue.MAX_ATTEMPTS
        db.commit()
    finally:
        db.close()

    queue.requeue_stale()
    db = session()
    try:
        row = db.get(Task, task_id)
        assert row.status == "failed"
        assert "اتقطعت" in (row.error or "")
    finally:
        db.close()


def test_a_failed_task_can_be_put_back_and_finish(nobody_runs_in_the_request, monkeypatch):
    monkeypatch.setattr(ai, "decide", two_step_model())
    headers = bearer("retry")

    r = client.post("/api/tasks", json={"goal": "مهمة هتفشل"}, headers=headers)
    task_id = r.json()["task_id"]
    db = session()
    try:
        db.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(status="failed", error="وقفت", finished_at=utc_ms())
        )
        db.commit()
    finally:
        db.close()

    retry = client.post(f"/api/tasks/{task_id}/retry", headers=headers)
    assert retry.status_code == 202, retry.text
    assert retry.json()["status"] == "queued"

    assert queue.drain(limit=1) == [task_id]
    done = client.get(f"/api/tasks/{task_id}", headers=headers).json()
    assert done["status"] == "done", done


def test_the_task_list_carries_the_unread_count(nobody_runs_in_the_request):
    headers = bearer("unread")
    r = client.post("/api/tasks", json={"goal": "مهمة للشارة"}, headers=headers)
    task_id = r.json()["task_id"]

    listing = client.get("/api/tasks", headers=headers).json()
    mine = next(t for t in listing["tasks"] if t["task_id"] == task_id)
    assert mine["status"] == "queued"
    assert mine["unread"] is False
    assert listing["open"] >= 1
    # A task that has not stopped yet cannot be retried.
    assert client.post(f"/api/tasks/{task_id}/retry", headers=headers).status_code == 409


def test_the_stream_needs_a_token():
    assert client.get("/api/tasks/stream").status_code == 401


def test_push_key_and_subscription_round_trip():
    headers = bearer("push")
    key = client.get("/api/push/public-key").json()
    if not push.available():
        assert key["available"] is False
        return
    assert key["available"] is True
    raw = base64.urlsafe_b64decode(key["key"] + "=" * (-len(key["key"]) % 4))
    assert len(raw) == 65 and raw[0] == 4  # uncompressed P-256 point

    endpoint = "https://push.example.com/sub/abc"
    sub = client.post(
        "/api/push/subscribe",
        json={"endpoint": endpoint, "keys": {"p256dh": "k", "auth": "a"}},
        headers=headers,
    )
    assert sub.status_code == 200, sub.text
    # The same browser subscribing twice stays one row.
    client.post(
        "/api/push/subscribe",
        json={"endpoint": endpoint, "keys": {"p256dh": "k2", "auth": "a2"}},
        headers=headers,
    )
    db = session()
    try:
        rows = db.scalars(
            select(PushSubscription).where(PushSubscription.endpoint == endpoint)
        ).all()
        assert len(rows) == 1 and rows[0].p256dh == "k2"
    finally:
        db.close()

    gone = client.post("/api/push/unsubscribe", json={"endpoint": endpoint}, headers=headers)
    assert gone.json()["removed"] == 1
    bad = client.post(
        "/api/push/subscribe",
        json={"endpoint": "not-a-url", "keys": {"p256dh": "k", "auth": "a"}},
        headers=headers,
    )
    assert bad.status_code == 400


def test_settle_survives_with_push_turned_off(nobody_runs_in_the_request, monkeypatch):
    """No subscriptions, no keys, no network: the answer is still delivered."""
    headers = bearer("no-push")
    r = client.post("/api/tasks", json={"goal": "مهمة بدون إشعار"}, headers=headers)
    task_id = r.json()["task_id"]
    db = session()
    try:
        db.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(status="done", result="خلصت", finished_at=utc_ms())
        )
        db.commit()
    finally:
        db.close()

    monkeypatch.setattr(push, "available", lambda: False)
    snapshot = queue.settle(task_id)
    assert snapshot is not None and snapshot["status"] == "done"
