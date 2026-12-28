"""The tool layer against the real modules' shapes.

Every adapter here is exercised with what the app's own functions actually
return (tuples, async functions, dicts), not with a convenient fake shape. If a
real signature changes, these tests fail instead of the loop failing in
production.
"""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import auth, files, images, search, video, voice  # noqa: E402
from app.tools.registry import (  # noqa: E402
    ToolRegistry,
    _coerce,
    register_default_tools,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 3000


def build(file_resolver=None, quota_spender=None) -> ToolRegistry:
    registry = ToolRegistry(quota_spender=quota_spender)
    register_default_tools(registry, file_resolver=file_resolver)
    return registry


def test_search_web_maps_a_real_result_dict(monkeypatch):
    async def fake_web_search(query, limit=8, lang=None):
        return {
            "query": query,
            "answer": "الدولار النهاردة 54.40 جنيه.",
            "results": [
                {"title": "سعر الدولار", "url": "https://example.com/usd", "snippet": "54.40", "source": "web"}
            ],
        }

    monkeypatch.setattr(search, "web_search", fake_web_search)
    result = build().execute("search_web", {"query": "سعر الدولار"})
    assert result.status == "ok"
    assert result.data["results"][0]["url"] == "https://example.com/usd"


def test_make_image_maps_the_four_item_tuple(monkeypatch):
    async def fake_make_image(prompt, style="ai", width=None, height=None, seed=None):
        return PNG, "image/png", "gemini", ""

    monkeypatch.setattr(images, "make_image", fake_make_image)
    result = build().execute("make_image", {"prompt": "شمس بتغيب على البحر"})
    assert result.status == "ok"
    assert result.data["content_type"] == "image/png"
    assert result.data["provider"] == "gemini"
    assert result.bytes == len(PNG)


def test_speak_maps_the_audio_tuple(monkeypatch):
    async def fake_synthesize(text, voice=None):
        return b"\x00" * 5000, "Achird", "audio/wav"

    monkeypatch.setattr(voice, "synthesize", fake_synthesize)
    result = build().execute("speak", {"text": "اختبار"})
    assert result.status == "ok"
    assert result.data["content_type"] == "audio/wav"
    assert result.data["voice"] == "Achird"
    assert result.bytes == 5000


def test_read_file_uses_the_text_tuple(monkeypatch):
    def resolver(file_id):
        return "ده نص ملف حقيقي بيتقرا من غير أي شبكة، وفيه كلام كفاية للتحقق.".encode("utf-8"), "notes.txt", "text/plain"

    result = build(file_resolver=resolver).execute("read_file", {"file_id": "f1"})
    assert result.status == "ok"
    assert "نص ملف حقيقي" in result.data["text"]
    assert result.data["name"] == "notes.txt"


def test_read_file_without_a_resolver_fails_clearly():
    result = build().execute("read_file", {"file_id": "f1"})
    assert result.status == "fatal"
    assert "محتاجة الملف" in result.error


def test_make_video_passes_the_job_dict(monkeypatch):
    async def fake_produce_video(topic, seconds=None, scenes=None):
        return {"job_id": "1766000000-abc123", "status": "rendering", "download_url": "https://x/y.mp4"}

    monkeypatch.setattr(video, "produce_video", fake_produce_video)
    result = build().execute("make_video", {"topic": "فانوس رمضان"})
    assert result.status == "ok"
    assert result.data["job_id"] == "1766000000-abc123"


def test_now_is_the_real_cairo_clock():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    result = build().execute("now", {})
    assert result.status == "ok"
    assert result.data["date"] == datetime.now(ZoneInfo("Africa/Cairo")).date().isoformat()


def test_send_message_stays_closed():
    result = build().execute("send_message", {"channel": "whatsapp", "to": "x", "body": "y"})
    assert result.status == "fatal"
    assert "الإرسال مش متظبط" in result.error


def test_async_tool_works_from_inside_a_running_loop(monkeypatch):
    """The loop may be driven from async code: the adapter must not call asyncio.run."""

    async def fake_synthesize(text, voice=None):
        return b"\x00" * 5000, "Achird", "audio/wav"

    monkeypatch.setattr(voice, "synthesize", fake_synthesize)
    registry = build()

    async def run_it():
        return registry.execute("speak", {"text": "اختبار"})

    result = asyncio.run(run_it())
    assert result.status == "ok"
    assert result.bytes == 5000


def test_a_spent_quota_stops_the_tool_with_a_clear_message():
    def spender(kind):
        raise auth.QuotaExceeded(f"وصلت لحد {kind} النهاردة. جرّب تاني بكرة.")

    result = build(quota_spender=spender).execute("now", {})
    # "now" has no quota kind, so it still runs.
    assert result.status == "ok"

    calls = []

    def counting(kind):
        calls.append(kind)
        raise auth.QuotaExceeded("وصلت لحد tts النهاردة. جرّب تاني بكرة.")

    result = build(quota_spender=counting).execute("speak", {"text": "اختبار"})
    assert result.status == "fatal"
    assert "وصلت لحد tts" in result.error
    assert calls == ["tts"]


def test_spend_quota_is_the_one_ceiling(tmp_path):
    from sqlalchemy.orm import Session as OrmSession

    from app.db import get_engine, init_db
    from app.models import User

    engine = get_engine(f"sqlite:///{(tmp_path / 'q.db').as_posix()}")
    init_db(engine)
    with OrmSession(engine) as db:
        user = User(id="usr_test", created_at=0, updated_at=0)
        db.add(user)
        db.commit()
        for _ in range(auth.FREE_LIMITS["tts"]):
            auth.spend_quota(db, user, "tts")
        with pytest.raises(auth.QuotaExceeded):
            auth.spend_quota(db, user, "tts")


def test_coerce_handles_every_real_shape():
    image = _coerce((PNG, "image/png", "pollinations", "https://image.pollinations.ai/p/x"))
    assert image.data["content_type"] == "image/png"
    assert image.data["provider"] == "pollinations"
    assert image.data["source_url"].startswith("https://")

    audio = _coerce((b"\x00" * 3000, "Achird", "audio/wav"))
    assert audio.data["voice"] == "Achird"
    assert audio.data["content_type"] == "audio/wav"

    text = _coerce(("نص الملف", "text"))
    assert text.data == {"text": "نص الملف", "kind": "text"}

    plain = _coerce({"answer": "x"})
    assert plain.data == {"answer": "x"}


def test_agent_loop_end_to_end_with_the_real_registry(tmp_path):
    """A whole task on the app's real schema, real registry and real adapters.

    Only the model is faked (the one seam the loop was designed around). The
    database engine is a throwaway SQLite file rather than the live Postgres,
    because a test must never write rows into the production database.
    """
    from sqlalchemy.orm import Session as OrmSession

    from app.agent import AgentLoop, ModelReply
    from app.db import get_engine, init_db
    from app.models import Task, TaskStep, User

    engine = get_engine(f"sqlite:///{(tmp_path / 'loop.db').as_posix()}")
    init_db(engine)

    def session_factory():
        return OrmSession(engine, expire_on_commit=False)

    setup = session_factory()
    setup.add(User(id="usr_loop", created_at=0, updated_at=0))
    setup.commit()
    setup.close()

    class FakeModel:
        def __init__(self):
            self.turns = 0

        def decide(self, *, system, messages, tools, timeout_s):
            self.turns += 1
            assert any(t["name"] == "now" for t in tools)
            if self.turns == 1:
                return ModelReply(tool_name="now", tool_args={})
            return ModelReply(text="النهاردة 29 ديسمبر 2026.")

    registry = build()
    loop = AgentLoop(FakeModel(), registry, session_factory, deadline_s=30)
    db = session_factory()
    try:
        task = loop.create_task(db, user_id="usr_loop", goal="هات التاريخ")
    finally:
        db.close()
    done = loop.run(task.id)

    assert done.status == "done"
    assert "2026" in (done.result or "")

    check = session_factory()
    steps = check.query(TaskStep).filter(TaskStep.task_id == task.id).order_by(TaskStep.idx).all()
    check.close()
    assert [s.kind for s in steps] == ["tool", "answer"]
    assert steps[0].tool == "now"
    assert steps[0].status == "ok"


def test_approval_round_trip_with_a_custom_sensitive_tool(tmp_path):
    """The gate itself: a sensitive tool waits, then runs once it is approved."""
    from sqlalchemy.orm import Session as OrmSession

    from app import approvals
    from app.agent import AgentLoop, ModelReply
    from app.db import get_engine, init_db
    from app.models import Approval, TaskStep, User
    from app.tools.registry import ToolRegistry, ToolSpec, ok

    engine = get_engine(f"sqlite:///{(tmp_path / 'approve.db').as_posix()}")
    init_db(engine)

    def session_factory():
        return OrmSession(engine, expire_on_commit=False)

    setup = session_factory()
    setup.add(User(id="usr_appr", created_at=0, updated_at=0))
    setup.commit()
    setup.close()

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="danger",
            description="إجراء حسّاس للاختبار",
            params_model=build().get("now").params_model,
            sensitive=True,
            timeout_s=5,
            quota_kind=None,
            idempotent=False,
            verify=lambda result: result.status == "ok",
            adapter=lambda args: ok({"done": True}),
        )
    )

    class FakeModel:
        def __init__(self):
            self.turns = 0

        def decide(self, *, system, messages, tools, timeout_s):
            self.turns += 1
            if self.turns == 1:
                return ModelReply(tool_name="danger", tool_args={})
            return ModelReply(text="خلصت بعد الموافقة.")

    loop = AgentLoop(FakeModel(), registry, session_factory, deadline_s=30)
    db = session_factory()
    try:
        task = loop.create_task(db, user_id="usr_appr", goal="اعمل الإجراء")
    finally:
        db.close()

    waiting = loop.run(task.id)
    assert waiting.status == "waiting_approval"

    check = session_factory()
    approval = check.query(Approval).filter(Approval.task_id == task.id).one()
    approvals.approve(check, approval.id, "usr_appr")
    check.close()

    done = loop.resume_after_approval(task.id)
    assert done.status == "done"
    assert "الموافقة" in (done.result or "")

    steps = session_factory()
    rows = steps.query(TaskStep).filter(TaskStep.task_id == task.id).order_by(TaskStep.idx).all()
    steps.close()
    assert rows[0].tool == "danger"
    assert rows[0].status == "ok"
