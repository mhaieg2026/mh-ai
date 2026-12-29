"""Conversations: stored on the server, one thread per topic, isolated from each other.

The model is the only thing faked here; the routes, the database and the quota
path are the real ones.
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import main  # noqa: E402
from app.main import app  # noqa: E402

client = TestClient(app)

_tokens: dict[str, str] = {}


def bearer(name: str = "conv") -> dict[str, str]:
    if name not in _tokens:
        r = client.post("/api/auth/device", json={"device": f"pytest-{name}"})
        assert r.status_code == 200, r.text
        _tokens[name] = r.json()["token"]
    return {"Authorization": f"Bearer {_tokens[name]}"}


@pytest.fixture
def seen(monkeypatch):
    """Capture the history each chat turn hands to the model."""
    calls: list[dict] = []

    async def fake_reply(text, history=None, **kwargs):
        calls.append({"text": text, "history": list(history or [])})
        return f"رد على: {text}", "fake"

    monkeypatch.setattr(main, "generate_reply", fake_reply)
    return calls


def test_create_list_rename_and_archive():
    headers = bearer("crud")
    created = client.post("/api/conversations", json={}, headers=headers)
    assert created.status_code == 201
    conv_id = created.json()["id"]

    listed = client.get("/api/conversations", headers=headers).json()["conversations"]
    assert [c["id"] for c in listed] == [conv_id]
    assert listed[0]["title"] == "محادثة جديدة"

    renamed = client.patch(
        f"/api/conversations/{conv_id}", json={"title": "  خطة الشغل  "}, headers=headers
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "خطة الشغل"

    archived = client.patch(f"/api/conversations/{conv_id}", json={"archived": True}, headers=headers)
    assert archived.json()["archived"] is True
    assert client.get("/api/conversations", headers=headers).json()["conversations"] == []
    hidden = client.get("/api/conversations?include_archived=true", headers=headers).json()
    assert len(hidden["conversations"]) == 1

    back = client.patch(f"/api/conversations/{conv_id}", json={"archived": False}, headers=headers)
    assert back.json()["archived"] is False
    assert len(client.get("/api/conversations", headers=headers).json()["conversations"]) == 1


def test_a_thread_keeps_its_own_context(seen):
    headers = bearer("thread")
    first = client.post(
        "/api/chat", json={"message": "اسمي محمد وعايز خطة مذاكرة"}, headers=headers
    )
    assert first.status_code == 200
    conv_id = first.json()["conversation_id"]
    assert first.json()["title"].startswith("اسمي محمد")

    second = client.post(
        "/api/chat",
        json={"message": "كمّل الخطة", "conversation_id": conv_id},
        headers=headers,
    )
    assert second.status_code == 200
    assert second.json()["conversation_id"] == conv_id

    # The second turn saw the first one: the thread is connected.
    assert any("اسمي محمد" in m["content"] for m in seen[1]["history"])

    stored = client.get(f"/api/conversations/{conv_id}", headers=headers).json()
    roles = [m["role"] for m in stored["messages"]]
    assert roles == ["user", "assistant", "user", "assistant"]


def test_a_new_thread_starts_clean(seen):
    headers = bearer("isolation")
    first = client.post("/api/chat", json={"message": "سر خاص: بحب القهوة السادة"}, headers=headers)
    conv_a = first.json()["conversation_id"]

    second = client.post("/api/chat", json={"message": "إيه أخبار النهاردة؟"}, headers=headers)
    conv_b = second.json()["conversation_id"]
    assert conv_b != conv_a

    # Nothing from the other thread reached this turn's context.
    assert seen[1]["history"] == []
    stored_b = client.get(f"/api/conversations/{conv_b}", headers=headers).json()
    assert [m["content"] for m in stored_b["messages"]][:1] == ["إيه أخبار النهاردة؟"]


def test_another_user_cannot_open_my_conversation(seen):
    mine = bearer("owner")
    theirs = bearer("stranger")
    created = client.post("/api/chat", json={"message": "حاجة خاصة"}, headers=mine).json()
    conv_id = created["conversation_id"]

    assert client.get(f"/api/conversations/{conv_id}", headers=theirs).status_code == 404
    assert (
        client.post(
            "/api/chat", json={"message": "اقرأها", "conversation_id": conv_id}, headers=theirs
        ).status_code
        == 404
    )


def test_an_old_browser_history_can_be_imported():
    headers = bearer("import")
    old = [
        {"role": "user", "content": "أول رسالة في المتصفح"},
        {"role": "assistant", "content": "وأول رد"},
    ]
    r = client.post("/api/conversations/import", json={"messages": old}, headers=headers)
    assert r.status_code == 201
    conv_id = r.json()["id"]
    stored = client.get(f"/api/conversations/{conv_id}", headers=headers).json()
    assert [m["content"] for m in stored["messages"]] == ["أول رسالة في المتصفح", "وأول رد"]
    assert stored["title"].startswith("أول رسالة")


def test_a_task_is_recorded_in_its_thread():
    headers = bearer("taskconv")
    conv = client.post("/api/conversations", json={"title": "مهام"}, headers=headers).json()

    r = client.post(
        "/api/tasks",
        json={"goal": "هات تاريخ النهاردة", "conversation_id": conv["id"]},
        headers=headers,
    )
    assert r.status_code == 202, r.text

    stored = client.get(f"/api/conversations/{conv['id']}", headers=headers).json()
    task_messages = [m for m in stored["messages"] if m["role"] == "task"]
    assert len(task_messages) == 1
    assert task_messages[0]["meta"]["task_id"] == r.json()["task_id"]


def test_the_stream_writes_the_reply_and_stores_it(monkeypatch):
    """Pieces arrive as events, and the finished reply is saved in the thread."""
    from app import main as main_module

    async def fake_stream(text, history=None, extra=None, system=None):
        for piece in ["أهلاً ", "يا محمد، ", "الخطة جاهزة."]:
            yield piece

    monkeypatch.setattr(main_module, "stream_reply", fake_stream)
    headers = bearer("stream")
    with client.stream(
        "POST", "/api/chat/stream", json={"message": "اكتبلي خطة"}, headers=headers
    ) as res:
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("text/event-stream")
        body = "".join(res.iter_text())
    assert "أهلاً" in body
    assert "conversation_id" in body

    import json as _json

    conv_id = None
    for line in body.split("\n\n"):
        if line.startswith("data:"):
            event = _json.loads(line[5:].strip())
            if event.get("conversation_id"):
                conv_id = event["conversation_id"]
    stored = client.get(f"/api/conversations/{conv_id}", headers=headers).json()
    texts = [m["content"] for m in stored["messages"]]
    assert "اكتبلي خطة" in texts
    assert any("الخطة جاهزة" in t for t in texts)
