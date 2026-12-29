"""الشخصيات: القايمة، الحفظ مع المحادثة، والبرومبت اللي بيوصل للموديل.

الموديل هو الحاجة الوحيدة المزيفة هنا: الراوتس وقاعدة البيانات والكوتة حقيقية.
اختبار «نفس السؤال على تلات شخصيات» بيتأكد إن كل شخصية بيوصلها برومبتها هي،
وإن البرومبت بيتغيّر لما الشخصية تتغيّر في نص المحادثة. إن الردود نفسها مختلفة
بالفعل ده بيتشاف بموديل حقيقي من `scripts/persona_check.py`.
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import main, personas  # noqa: E402
from app.main import app  # noqa: E402

client = TestClient(app)

_tokens: dict[str, str] = {}


def bearer(name: str = "persona") -> dict[str, str]:
    if name not in _tokens:
        r = client.post("/api/auth/device", json={"device": f"pytest-{name}"})
        assert r.status_code == 200, r.text
        _tokens[name] = r.json()["token"]
    return {"Authorization": f"Bearer {_tokens[name]}"}


@pytest.fixture
def prompts(monkeypatch):
    """Capture the system prompt each turn hands to the model."""
    seen: list[str | None] = []

    async def fake_reply(text, history=None, **kwargs):
        seen.append(kwargs.get("system"))
        return f"رد على: {text}", "fake"

    monkeypatch.setattr(main, "generate_reply", fake_reply)
    return seen


def test_the_picker_gets_the_list_without_the_prompts():
    r = client.get("/api/personas")
    assert r.status_code == 200
    data = r.json()
    ids = [p["id"] for p in data["personas"]]
    assert ids[0] == data["default"] == "default"
    assert {"friend", "advisor", "manager", "coach"} <= set(ids)
    for p in data["personas"]:
        assert p["name"] and p["glyph"] and p["tagline"]
        assert "prompt" not in p, "بلوك الشخصية بيفضل على السيرفر"


def test_the_choice_is_saved_with_the_conversation():
    headers = bearer("saved")
    created = client.post("/api/conversations", json={"persona": "coach"}, headers=headers)
    assert created.status_code == 201
    conv = created.json()
    assert conv["persona"] == "coach"

    read = client.get(f"/api/conversations/{conv['id']}", headers=headers).json()
    assert read["persona"] == "coach"

    switched = client.patch(
        f"/api/conversations/{conv['id']}", json={"persona": "advisor"}, headers=headers
    )
    assert switched.status_code == 200
    assert switched.json()["persona"] == "advisor"

    again = client.get(f"/api/conversations/{conv['id']}", headers=headers).json()
    assert again["persona"] == "advisor"

    listed = client.get("/api/conversations", headers=headers).json()["conversations"]
    assert listed[0]["persona"] == "advisor"


def test_an_unknown_persona_is_refused():
    headers = bearer("unknown")
    conv = client.post("/api/conversations", json={}, headers=headers).json()

    assert (
        client.patch(
            f"/api/conversations/{conv['id']}", json={"persona": "pirate"}, headers=headers
        ).status_code
        == 400
    )
    assert (
        client.post("/api/chat", json={"message": "هاي", "persona": "pirate"}, headers=headers).status_code
        == 400
    )
    assert (
        client.post("/api/conversations", json={"persona": "pirate"}, headers=headers).status_code
        == 400
    )


def test_the_default_persona_keeps_the_plain_prompt():
    assert personas.system_prompt(None) == personas.SYSTEM_PROMPT
    assert personas.system_prompt("default") == personas.SYSTEM_PROMPT
    assert personas.system_prompt("مش_موجودة") == personas.SYSTEM_PROMPT


def test_every_persona_brings_its_own_block():
    blocks = {p.id: personas.system_prompt(p.id) for p in personas.PERSONAS}
    assert len(set(blocks.values())) == len(blocks), "شخصيتين بنفس البرومبت"
    for pid, prompt in blocks.items():
        if pid == personas.DEFAULT_PERSONA_ID:
            assert prompt == personas.SYSTEM_PROMPT
            continue
        # بلوك الشخصية في الأول، والقواعد المشتركة بعدها زي ما هي
        assert prompt.startswith("## ٠) الشخصية")
        assert prompt.endswith(personas.SYSTEM_PROMPT)


def test_the_same_question_gets_each_personas_own_prompt(prompts):
    """نفس السؤال على تلات شخصيات: تلات برومبتات، كل واحد بأسلوبه."""
    headers = bearer("three")
    question = "عايز أبدأ مشروع صغير، أبدأ إزاي؟"
    for pid in ("friend", "advisor", "manager"):
        r = client.post("/api/chat", json={"message": question, "persona": pid}, headers=headers)
        assert r.status_code == 200
        assert r.json()["persona"] == pid

    assert len(prompts) == 3
    friend, advisor, manager = prompts

    # كل واحد فيه تعريفه وشكل الرد بتاعه
    assert "صاحبك" in friend
    assert "توصيتي" in advisor
    assert "الخطوة الجاية" in manager

    # ومفيش خلط: تعليمات شخصية مش بتبان في شخصية تانية
    assert "توصيتي" not in friend and "توصيتي" not in manager
    assert "الخطوة الجاية" not in friend and "الخطوة الجاية" not in advisor
    assert "صاحبك" not in advisor and "صاحبك" not in manager

    # والقواعد المشتركة (مصري، صدق، مفيش ماركداون) شغالة في التلاتة
    for prompt in (friend, advisor, manager):
        assert "بالعامية المصرية" in prompt
        assert "متخترعش معلومة" in prompt


def test_switching_mid_conversation_keeps_the_thread(prompts):
    headers = bearer("switch")
    first = client.post(
        "/api/chat", json={"message": "عايز أذاكر", "persona": "friend"}, headers=headers
    ).json()
    conv_id = first["conversation_id"]

    second = client.post(
        "/api/chat",
        json={"message": "كمّل", "conversation_id": conv_id, "persona": "coach"},
        headers=headers,
    ).json()
    assert second["conversation_id"] == conv_id
    assert second["persona"] == "coach"
    assert "صاحبك" in prompts[0]
    assert "مدرّبه" in prompts[1]

    # المحادثة نفسها محفوظة، والشخصية الجديدة اتحفظت معاها
    stored = client.get(f"/api/conversations/{conv_id}", headers=headers).json()
    assert stored["persona"] == "coach"
    assert len(stored["messages"]) == 4

    # وطلب من غير persona بيكمّل بنفس شخصية المحادثة
    third = client.post(
        "/api/chat", json={"message": "وبعدين؟", "conversation_id": conv_id}, headers=headers
    ).json()
    assert third["persona"] == "coach"
    assert "مدرّبه" in prompts[2]


def test_the_stream_carries_the_persona(monkeypatch):
    seen: list[str | None] = []

    async def fake_stream(text, history=None, extra=None, system=None):
        seen.append(system)
        yield "تم."

    monkeypatch.setattr(main, "stream_reply", fake_stream)
    headers = bearer("stream")
    with client.stream(
        "POST", "/api/chat/stream", json={"message": "خطة", "persona": "manager"}, headers=headers
    ) as res:
        assert res.status_code == 200
        body = "".join(res.iter_text())

    assert seen and "مدير أعمال" in seen[0]
    assert '"persona": "manager"' in body
