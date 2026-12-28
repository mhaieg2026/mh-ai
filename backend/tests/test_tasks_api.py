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


def test_sensitive_tool_waits_for_approval_then_runs(monkeypatch):
    calls = {"n": 0}

    def fake_decide(*, system, messages, tools, timeout_s):
        calls["n"] += 1
        if calls["n"] == 1:
            return ModelReply(
                tool_name="send_message",
                tool_args={"channel": "whatsapp", "to": "201000000000", "body": "الدولار 54.40"},
            )
        return ModelReply(text="تمام، بعت.")

    monkeypatch.setattr(ai, "decide", fake_decide)
    headers = bearer("approve")
    r = client.post("/api/tasks", json={"goal": "ابعتلي سعر الدولار واتساب"}, headers=headers)
    task_id = r.json()["task_id"]

    waiting = wait_for(task_id, headers, {"waiting_approval", "done", "failed"})
    assert waiting["status"] == "waiting_approval", waiting
    assert waiting["approval"]["action"] == "send_message"
    assert "54.40" in waiting["approval"]["summary"]

    listed = client.get("/api/approvals", headers=headers).json()["approvals"]
    assert any(a["id"] == waiting["approval"]["id"] for a in listed)

    decided = client.post(
        f"/api/approvals/{waiting['approval']['id']}", json={"decision": "approve"}, headers=headers
    )
    assert decided.status_code == 200, decided.text

    # The action itself is closed on purpose in phase 1: the task must fail with
    # the honest message, never pretend it sent something.
    after = wait_for(task_id, headers, {"failed", "done"})
    assert after["status"] == "failed"
    assert "الإرسال مش متظبط" in (after["error"] or "")


def test_approval_can_be_rejected(monkeypatch):
    calls = {"n": 0}

    def fake_decide(*, system, messages, tools, timeout_s):
        calls["n"] += 1
        if calls["n"] == 1:
            return ModelReply(
                tool_name="send_message",
                tool_args={"channel": "email", "to": "a@b.c", "body": "نص"},
            )
        return ModelReply(text="خلاص.")

    monkeypatch.setattr(ai, "decide", fake_decide)
    headers = bearer("reject")
    task_id = client.post("/api/tasks", json={"goal": "ابعت إيميل"}, headers=headers).json()["task_id"]
    waiting = wait_for(task_id, headers, {"waiting_approval", "done", "failed"})
    approval_id = waiting["approval"]["id"]

    r = client.post(f"/api/approvals/{approval_id}", json={"decision": "reject"}, headers=headers)
    assert r.status_code == 200
    after = wait_for(task_id, headers, {"failed", "done"})
    assert after["status"] == "failed"
    assert "رفضت" in (after["error"] or "")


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
