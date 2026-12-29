"""The task endpoints: start, watch, approve.

The model is the only thing faked here; the loop, the registry, the database and
the quota path are the real ones.
"""

import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import ai, tasks_api  # noqa: E402
from app.agent import ModelReply  # noqa: E402
from app.main import app  # noqa: E402
from app.tools.registry import ToolRegistry, register_default_tools  # noqa: E402

client = TestClient(app)

_tokens: dict[str, str] = {}


def bearer(name: str = "tasks") -> dict[str, str]:
    if name not in _tokens:
        r = client.post("/api/auth/device", json={"device": f"pytest-{name}"})
        assert r.status_code == 200, r.text
        _tokens[name] = r.json()["token"]
    return {"Authorization": f"Bearer {_tokens[name]}"}


def wait_for(task_id: str, headers: dict, wanted: set[str], timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        r = client.get(f"/api/tasks/{task_id}", headers=headers)
        assert r.status_code == 200, r.text
        last = r.json()
        if last.get("status") in wanted:
            return last
        time.sleep(0.2)
    raise AssertionError(f"task stuck in {last.get('status')}: {last}")


def test_empty_goal_is_a_400():
    r = client.post("/api/tasks", json={"goal": " "}, headers=bearer())
    assert r.status_code == 400
    assert "المهمة" in r.json()["detail"]


def test_anonymous_cannot_start_a_task():
    assert client.post("/api/tasks", json={"goal": "هات التاريخ"}).status_code == 401


def test_task_runs_to_done(monkeypatch):
    calls = {"n": 0}

    def fake_decide(*, system, messages, tools, timeout_s):
        calls["n"] += 1
        if calls["n"] == 1:
            return ModelReply(tool_name="now", tool_args={})
        return ModelReply(text="النهاردة 29 ديسمبر 2026.")

    monkeypatch.setattr(ai, "decide", fake_decide)
    headers = bearer()
    r = client.post("/api/tasks", json={"goal": "هات تاريخ النهاردة"}, headers=headers)
    assert r.status_code == 202
    body = r.json()
    assert body["task_id"].startswith("tsk_")
    assert body["stream"].startswith("/api/tasks/")

    done = wait_for(body["task_id"], headers, {"done", "failed"})
    assert done["status"] == "done", done
    assert "2026" in done["result"]
    kinds = [s["kind"] for s in done["steps"]]
    assert kinds == ["tool", "answer"]
    assert done["steps"][0]["tool"] == "now"


def test_closed_tool_fails_before_any_approval(monkeypatch):
    """Sending is closed in phase 1: no approval for something that cannot run."""

    def fake_decide(*, system, messages, tools, timeout_s):
        return ModelReply(
            tool_name="send_message",
            tool_args={"channel": "whatsapp", "to": "201000000000", "body": "الدولار 54.40"},
        )

    monkeypatch.setattr(ai, "decide", fake_decide)
    headers = bearer("approve")
    r = client.post("/api/tasks", json={"goal": "ابعتلي سعر الدولار واتساب"}, headers=headers)
    task_id = r.json()["task_id"]

    after = wait_for(task_id, headers, {"failed", "done", "waiting_approval"})
    assert after["status"] == "failed", after
    assert "مش متاحة" in (after["error"] or "")
    assert client.get("/api/approvals", headers=headers).json()["approvals"] == []


def test_a_task_belongs_to_its_owner(monkeypatch):
    monkeypatch.setattr(
        ai, "decide", lambda **kw: ModelReply(text="تمام")
    )
    owner = bearer("owner")
    other = bearer("intruder")
    task_id = client.post("/api/tasks", json={"goal": "مهمة صغيرة"}, headers=owner).json()["task_id"]
    wait_for(task_id, owner, {"done", "failed"})
    assert client.get(f"/api/tasks/{task_id}", headers=other).status_code == 404


def test_event_stream_needs_a_token():
    assert client.get("/api/tasks/tsk_nope/events").status_code == 401


def test_now_tool_is_narrow_and_only_registered_tools_exist():
    registry = ToolRegistry()
    register_default_tools(registry)
    now = registry.get("now")
    assert now is not None
    schema = now.params_model.model_json_schema()
    assert schema.get("properties") in ({}, None)
    assert now.quota_kind is None
    assert now.sensitive is False

    # Nothing reaches a tool that is not in the contract.
    for name in ("shell", "read_any_file", "http_get", "python"):
        assert registry.get(name) is None
        result = registry.execute(name, {})
        assert result.status == "fatal"


def test_inline_mode_can_never_be_enabled_in_production(monkeypatch):
    """MH_TASKS_INLINE is a test switch only: production always uses the pool."""
    import importlib

    from app import tasks_api as mod

    monkeypatch.setenv("MH_TASKS_INLINE", "1")
    monkeypatch.setattr(mod.settings, "app_env", "production")
    try:
        importlib.reload(mod)
        assert mod.INLINE is False
    finally:
        monkeypatch.undo()
        importlib.reload(mod)


def test_loop_prompt_does_not_name_the_user():
    from app.agent import DEFAULT_SYSTEM

    assert "محمد" not in DEFAULT_SYSTEM
    assert "صاحب الحساب" in DEFAULT_SYSTEM


def test_a_decided_approval_answers_in_arabic(monkeypatch):
    """A second decision is a 409 whose words are Arabic, never a state name."""
    from sqlalchemy.orm import Session as OrmSession

    from app import approvals
    from app.agent import AgentLoop
    from app.db import get_engine
    from app.tasks_api import _loop  # noqa: F401  (same registry the routes use)
    from app.models import User

    headers = bearer("approval-words")
    db = OrmSession(get_engine(), expire_on_commit=False)
    try:
        user = db.query(User).filter(User.email.is_(None)).order_by(User.created_at.desc()).first()
        loop = tasks_api._loop(user.id)
        task = loop.create_task(db, user_id=user.id, goal="موافقة للاختبار")
        row = approvals.create(
            db,
            user_id=user.id,
            task_id=task.id,
            step_id=None,
            action="danger",
            summary="إجراء للاختبار",
            payload={},
        )
        db.commit()
        approval_id = row.id
    finally:
        db.close()

    first = client.post(f"/api/approvals/{approval_id}", json={"decision": "reject"}, headers=headers)
    assert first.status_code == 200, first.text
    second = client.post(f"/api/approvals/{approval_id}", json={"decision": "reject"}, headers=headers)
    assert second.status_code == 409
    detail = second.json()["detail"]
    assert "not_pending" not in detail
    assert "اتقررت" in detail or "انتهت" in detail or "موجودة" in detail
