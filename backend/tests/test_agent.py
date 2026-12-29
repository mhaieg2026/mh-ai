"""Agent loop and approval-gate tests. No network, no real model, no real tools."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import approvals
from app.agent import AgentLoop, ModelReply, reap_stale_tasks
from app.db import get_engine, init_db, new_id
from app.models import Approval, Task, TaskStep, User
from app.tools.registry import (
    ReadFileParams,
    NowParams,
    SearchWebParams,
    SendMessageParams,
    ToolRegistry,
    ToolSpec,
    fatal,
    ok,
    verify_search_web,
    verify_send_message,
)

NOW = 1_800_000_000_000


class FakeModel:
    """Scripted model: returns the next reply, records what it was asked."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def decide(self, *, system, messages, tools, timeout_s):
        self.calls += 1
        if not self.script:
            return ModelReply(text="خلصت.")
        item = self.script.pop(0)
        if callable(item):
            return item(self.calls)
        return item


@pytest.fixture
def env(tmp_path):
    engine = get_engine(f"sqlite:///{(tmp_path / 'agent.db').as_posix()}")
    init_db(engine)
    factory = lambda: Session(engine)  # noqa: E731
    db = factory()
    db.add(User(id="u1", created_at=NOW, updated_at=NOW))
    db.commit()
    db.close()
    yield engine, factory
    engine.dispose()


def make_registry(calls, *, send_result=None, search_results=None):
    """A registry with fake adapters that count their invocations."""
    registry = ToolRegistry()

    def search_adapter(args):
        calls.append(("search_web", args))
        results = search_results if search_results is not None else [{"title": "t", "url": "https://e.com"}]
        return ok({"results": results}, bytes_=100)

    def send_adapter(args):
        calls.append(("send_message", args))
        return send_result or ok({"sent": True})

    registry.register(
        ToolSpec("search_web", "بحث", SearchWebParams, False, 5, "search", True,
                 verify=verify_search_web, adapter=search_adapter)
    )
    registry.register(
        ToolSpec("send_message", "إرسال", SendMessageParams, True, 5, "send", False,
                 verify=verify_send_message, adapter=send_adapter)
    )
    registry.register(
        ToolSpec("now", "وقت", NowParams, False, 2, None, True,
                 verify=lambda r: r.ok, adapter=lambda a: ok({"iso": "x"}))
    )
    return registry


def new_task(loop, factory, goal="اعمل حاجة"):
    db = factory()
    try:
        return loop.create_task(db, user_id="u1", goal=goal).id
    finally:
        db.close()


def task_row(factory, task_id):
    db = factory()
    try:
        return db.get(Task, task_id)
    finally:
        db.close()


def steps_of(factory, task_id):
    db = factory()
    try:
        return db.scalars(select(TaskStep).where(TaskStep.task_id == task_id).order_by(TaskStep.idx)).all()
    finally:
        db.close()


def pending_approval(factory, task_id):
    db = factory()
    try:
        return db.scalar(select(Approval).where(Approval.task_id == task_id, Approval.status == "pending"))
    finally:
        db.close()


def test_sensitive_tool_pauses_task(env):
    _, factory = env
    calls = []
    model = FakeModel([
        ModelReply(tool_name="send_message", tool_args={"channel": "whatsapp", "to": "+2010", "body": "أهلا"}),
        ModelReply(text="اتبعتت"),
    ])
    loop = AgentLoop(model, make_registry(calls), factory, now=lambda: NOW)
    task_id = new_task(loop, factory)

    task = loop.run(task_id)

    assert task.status == "waiting_approval"
    assert calls == []  # the adapter never ran
    approval = pending_approval(factory, task_id)
    assert approval is not None and approval.action == "send_message"
    assert approval.step_id and approval.expires_at == NOW + approvals.DEFAULT_TTL_MS
    tool_steps = [s for s in steps_of(factory, task_id) if s.kind == "tool"]
    assert len(tool_steps) == 1 and tool_steps[0].status == "pending"


def test_resume_after_approval_runs_the_tool_once(env):
    _, factory = env
    calls = []
    model = FakeModel([
        ModelReply(tool_name="send_message", tool_args={"channel": "whatsapp", "to": "+2010", "body": "أهلا"}),
        ModelReply(text="اتبعتت"),
    ])
    loop = AgentLoop(model, make_registry(calls), factory, now=lambda: NOW)
    task_id = new_task(loop, factory)
    loop.run(task_id)

    db = factory()
    try:
        approval = db.scalar(select(Approval).where(Approval.task_id == task_id))
        approvals.approve(db, approval.id, "u1", now=NOW)
    finally:
        db.close()

    task = loop.resume_after_approval(task_id)

    assert task.status == "done"
    assert [c[0] for c in calls] == ["send_message"]
    db = factory()
    try:
        consumed = db.scalar(select(Approval).where(Approval.task_id == task_id))
        assert consumed.consumed_at == NOW
    finally:
        db.close()


def test_second_resume_does_not_execute_again(env):
    _, factory = env
    calls = []
    model = FakeModel([
        ModelReply(tool_name="send_message", tool_args={"channel": "email", "to": "a@b.c", "body": "hi"}),
        ModelReply(text="تمام"),
    ])
    loop = AgentLoop(model, make_registry(calls), factory, now=lambda: NOW)
    task_id = new_task(loop, factory)
    loop.run(task_id)

    db = factory()
    try:
        approval = db.scalar(select(Approval).where(Approval.task_id == task_id))
        approvals.approve(db, approval.id, "u1", now=NOW)
    finally:
        db.close()

    loop.resume_after_approval(task_id)
    again = loop.resume_after_approval(task_id)

    assert again.status == "done"
    assert len(calls) == 1


def test_looping_task_stops_at_step_limit(env):
    _, factory = env
    calls = []

    def always_new_search(_call_no):
        return ModelReply(tool_name="search_web", tool_args={"query": f"سؤال {new_id('q')}"})

    model = FakeModel([always_new_search] * 20)
    loop = AgentLoop(model, make_registry(calls), factory, max_steps=4, now=lambda: NOW)
    task_id = new_task(loop, factory)

    task = loop.run(task_id)

    assert task.status == "failed"
    assert "خطوات" in (task.error or "")
    assert len(steps_of(factory, task_id)) <= 4


def test_reap_marks_expired_lease_failed(env):
    _, factory = env
    model = FakeModel([ModelReply(text="x")])
    loop = AgentLoop(model, make_registry([]), factory, now=lambda: NOW)
    stale = new_task(loop, factory, "مهمة قديمة")
    live = new_task(loop, factory, "مهمة شغالة")

    db = factory()
    try:
        db.execute(update(Task).where(Task.id == stale).values(status="running", lease_owner="w1", lease_expires_at=NOW - 1))
        db.execute(update(Task).where(Task.id == live).values(status="running", lease_owner="w1", lease_expires_at=NOW + 60_000))
        db.commit()
        assert reap_stale_tasks(db, now=NOW) == 1
    finally:
        db.close()

    assert task_row(factory, stale).status == "failed"
    assert "اتقطعت" in (task_row(factory, stale).error or "")
    assert task_row(factory, live).status == "running"


def test_result_without_source_is_rejected(env):
    _, factory = env
    calls = []
    model = FakeModel([
        ModelReply(tool_name="search_web", tool_args={"query": "سعر الذهب"}),
        ModelReply(tool_name="search_web", tool_args={"query": "سعر الذهب"}),
        ModelReply(tool_name="search_web", tool_args={"query": "سعر الذهب"}),
        ModelReply(text="لقيت الإجابة"),
    ])
    registry = make_registry(calls, search_results=[{"title": "بلا مصدر", "url": ""}])
    loop = AgentLoop(model, registry, factory, now=lambda: NOW)
    task_id = new_task(loop, factory)

    task = loop.run(task_id)

    assert task.status == "failed"
    assert task.result is None
    assert len(calls) == 3  # one try plus two retries, then stop
    assert all(s.status == "error" for s in steps_of(factory, task_id) if s.kind == "tool")


def test_model_call_budget_is_reserved_before_calling(env):
    _, factory = env
    calls = []
    model = FakeModel([
        ModelReply(tool_name="now", tool_args={}),
        ModelReply(text="خلصت"),
    ])
    loop = AgentLoop(model, make_registry(calls), factory, max_llm_calls=1, now=lambda: NOW)
    task_id = new_task(loop, factory)

    task = loop.run(task_id)

    assert task.status == "failed"
    assert "نداءات الموديل" in (task.error or "")
    assert model.calls == 1
    assert task_row(factory, task_id).llm_calls_used == 1


def test_approval_gate_units(env):
    _, factory = env
    db = factory()
    try:
        approval = approvals.create(
            db,
            user_id="u1",
            task_id=None,
            step_id=None,
            action="send_message",
            summary="هبعت رسالة",
            payload={"channel": "whatsapp", "to": "+2010", "body": "hi"},
            now=NOW,
        )
        with pytest.raises(approvals.ApprovalStateError):
            approvals.consume(db, approval.id, step_id=None, args_hash="x", now=NOW)

        approvals.approve(db, approval.id, "u1", now=NOW)
        with pytest.raises(approvals.ApprovalStateError) as second:
            approvals.approve(db, approval.id, "u1", now=NOW)
        assert second.value.reason == "not_pending"

        good_hash = approvals.canonical_args_hash(approval.payload)
        with pytest.raises(approvals.ApprovalStateError):
            approvals.consume(db, approval.id, step_id=None, args_hash="wrong", now=NOW)

        approvals.consume(db, approval.id, step_id=None, args_hash=good_hash, now=NOW)
        with pytest.raises(approvals.ApprovalStateError) as third:
            approvals.consume(db, approval.id, step_id=None, args_hash=good_hash, now=NOW)
        assert third.value.reason == "already_consumed"

        expiring = approvals.create(
            db, user_id="u1", task_id=None, step_id=None, action="delete",
            summary="هحذف", payload={"target": "x"}, ttl_ms=10, now=NOW,
        )
        assert approvals.expire_due(db, now=NOW + 11) == 1
        with pytest.raises(approvals.ApprovalStateError) as expired:
            approvals.approve(db, expiring.id, "u1", now=NOW + 11)
        assert expired.value.reason in {"expired", "not_pending"}
    finally:
        db.close()


def test_unknown_tool_fails_cleanly(env):
    _, factory = env
    model = FakeModel([ModelReply(tool_name="does_not_exist", tool_args={})])
    loop = AgentLoop(model, make_registry([]), factory, now=lambda: NOW)
    task_id = new_task(loop, factory)

    task = loop.run(task_id)

    assert task.status == "failed"
    assert "does_not_exist" in (task.error or "")


def test_send_message_adapter_never_fakes_success():
    from app.tools.registry import ToolRegistry as Registry, register_default_tools

    registry = Registry()
    register_default_tools(registry)
    result = registry.execute("send_message", {"channel": "whatsapp", "to": "+2010", "body": "hi"})
    assert result.status == "fatal"
    assert result.data == {}


def test_failed_verifications_are_capped_across_the_task(env):
    _, factory = env
    calls = []

    def always_new_query(_call_no):
        return ModelReply(tool_name="search_web", tool_args={"query": f"سؤال {new_id('q')}"})

    model = FakeModel([always_new_query] * 20)
    registry = make_registry(calls, search_results=[{"title": "بلا مصدر", "url": ""}])
    loop = AgentLoop(model, registry, factory, max_steps=8, now=lambda: NOW)
    task_id = new_task(loop, factory)

    task = loop.run(task_id)

    assert task.status == "failed"
    assert len(calls) == 3  # three failed verifications, then stop
    assert "التحقق" in (task.error or "")


def test_plain_text_unwraps_the_envelope_and_drops_markdown():
    """What the user reads is the answer, not the JSON or the asterisks."""
    from app.agent import plain_text

    assert plain_text('{"answer": "الدولار ٥٣.٨٣ جنيه"}') == "الدولار ٥٣.٨٣ جنيه"
    assert plain_text("**الخلاصة**\n## تفاصيل\n- نقطة") == "الخلاصة\nتفاصيل\n- نقطة"
    assert plain_text("```\nنص الكود\n```") == "نص الكود"   # fences never reach the user
    assert "`" not in plain_text("شوف `الكود` ده")


def test_a_tool_that_cannot_run_does_not_kill_the_task(env):
    """read_file has no file in a background task; the agent must be able to move on."""
    _, factory = env
    calls = []
    registry = make_registry(calls)

    def broken_adapter(args):
        calls.append(("read_file", args))
        return fatal("قراءة الملفات محتاجة الملف يبعت مع الطلب")

    registry.register(
        ToolSpec("read_file", "اقرا ملف", ReadFileParams, False, 5, "file", True,
                 verify=lambda r: True, adapter=broken_adapter)
    )
    model = FakeModel([
        ModelReply(tool_name="read_file", tool_args={"file_id": "f1"}),
        ModelReply(tool_name="search_web", tool_args={"query": "سعر الدولار"}),
        ModelReply(text="الدولار زي ما قالت النتيجة"),
    ])
    loop = AgentLoop(model, registry, factory, now=lambda: NOW)
    task_id = new_task(loop, factory)

    task = loop.run(task_id)

    assert task.status == "done", task.error
    assert [name for name, _ in calls] == ["read_file", "search_web"]
